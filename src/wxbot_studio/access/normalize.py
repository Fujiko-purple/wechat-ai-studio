"""access.normalize · 消息正文规范化与消息身份（msg_uid）生成。

状态：M0 实现（W4 分片 A：只读接入 + 消息入库）。当前身份算法版本 msgid-v1。

职责：
- normalize_content(text)：NFKC + 去零宽/BOM + 统一换行 + 折叠空白，必须幂等
- make_msg_uid(...)：server_id 为正整数时用 'svr:<十进制>'；否则按母文档 §5.3.1-3 的
  规范化 JSON 数组做 sha256，产出 'h1:<hex 前 32 位>'
- detect_identity_conflict(...)：同一 server_id 指向不同群时「停止自动合并」的判定工具

不做：
- 不查库、不读配置、不写状态；时钟与连接一律由调用方注入（纯函数优先）
- 不静默改变既有 msg_uid：升级算法必须同时改 IDENTITY_VERSION 并先生成审计映射（§5.3.1-7）
- 不宣称「只靠正文哈希绝对无碰撞」（§5.3.1-6，详见 make_msg_uid 的 docstring）

契约：docs/contracts/access-event.md；母文档 §5.3.1；docs/contracts/database-schema.md §2.3
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass

#: 消息身份算法版本。升级算法必须改它（§5.3.1-7：先生成审计映射，不许静默批量改既有 msg_uid）。
IDENTITY_VERSION = "msgid-v1"

#: messages.identity_version 是 INTEGER 列（schema 定死，见 database-schema.md §2.3），
#: 而哈希输入里要用可读的算法 token。两者是同一件事的两种表示，必须同步升级。
IDENTITY_VERSION_NUMBER = 1
IDENTITY_VERSION_NUMBERS = {IDENTITY_VERSION: IDENTITY_VERSION_NUMBER}

#: server_id 身份前缀（§5.3.1-1）。
UID_PREFIX_SERVER = "svr:"
#: 备用身份前缀。h1 对应 identity_version 序号 1；升到 msgid-v2 时必须改成 h2，
#: 否则新旧算法会在同一个前缀下混出两种口径的 uid。
UID_PREFIX_HASH = "h1:"

#: §5.3.1-3 规定的哈希输入数组顺序，逐字写死在这里。
#: 顺序/元素名一变，全库既有 msg_uid 的命中立刻失效，所以任何改动都必须升版本并写审计映射。
HASH_INPUT_ORDER = (
    "identity_version",
    "group_wx_id",
    "sender_wxid",
    "ts_ms",
    "msg_type",
    "normalized_content",
    "quote_uid",
    "media_content_hash",
    "source_local_id",
)

#: 规范化 JSON 的固定写法：不排序键（数组顺序已经定死）、紧凑分隔符、不转义非 ASCII。
#: 这三个参数就是身份算法的一部分，改一个都会让全库 uid 变样。
JSON_ENSURE_ASCII = False
JSON_SEPARATORS = (",", ":")
JSON_SORT_KEYS = False

#: 零宽字符 + BOM。它们不可见却会让「看起来一样」的两条正文算出不同哈希。
#: 注意 U+200D（ZWJ）也在表内：代价是 ZWJ 连接的表情序列会被拆成单个字符。
#: 取这个取舍是因为消息身份必须稳定可复算，而 ZWJ 常由复制粘贴随机带入；
#: 如果将来要保留 ZWJ 语义，只能升 identity_version，不能就地改表。
ZERO_WIDTH_CHARS = "\u200b\u200c\u200d\u2060\ufeff\u180e"
_ZERO_WIDTH_TABLE = {ord(ch): None for ch in ZERO_WIDTH_CHARS}

#: 换行统一：CRLF / CR / Unicode 行分隔符 / NEL 一律变 \n。
_NEWLINE_RE = re.compile("\r\n|\r|\u2028|\u2029|\u0085")
#: 横向空白（空格、Tab、以及 NFKC 后的 NBSP）折叠成单空格；不吞换行。
_HSPACE_RE = re.compile(r"[^\S\n]+")
#: 去掉换行两侧的空格，避免「行尾空格」参与身份。
_AROUND_NEWLINE_RE = re.compile(r" *\n *")
#: 连续空行折叠成一行。
_BLANK_LINES_RE = re.compile(r"\n+")

#: 正整数 server_id 的上限，仅用于挡明显脏数据（10^19 已超 int64）。
_MAX_SERVER_ID = 2 ** 63 - 1

#: svr 身份天生不含群：复用同一 server_id 前必须校验 group_scope_id 一致（§5.3.1-2）。
CONFLICT_HINT_SERVER = "svr 身份不含群；复用该 server_id 前必须校验 group_scope_id 一致（§5.3.1-2）"
#: 备用身份里带了源端行 ID：重放幂等靠它，正文哈希只负责区分不同消息。
CONFLICT_HINT_LOCAL = "备用身份已含 source_local_id，重放幂等由它保证（§5.3.1-5）"
#: 备用身份没有 source_local_id：只有正文哈希，必须承认 §5.3.1-6 的限制。
CONFLICT_HINT_HASH = "备用身份无 source_local_id；两条真实消息正文完全相同则无法区分（§5.3.1-6）"


def normalize_content(text) -> str:
    """规范化消息正文（幂等：normalize_content(normalize_content(x)) == normalize_content(x)）。

    步骤顺序固定（换顺序会改变既有哈希，等于改身份算法）：
      1. None / 非字符串 -> str 化，None 视为空串
      2. NFKC：全角转半角、兼容字符归并（'：' -> ':'、'Ａ' -> 'A'）
      3. 删除零宽字符与 BOM
      4. 统一换行（\r\n / \r / U+2028 / U+2029 / U+0085 -> \n）
      5. 折叠空白：横向空白折叠为单空格、去掉换行两侧空格、连续空行折叠为一行
      6. 去掉首尾空白

    为什么要 NFKC 而不是直接原样比较：微信客户端会把同一串文字在不同输入法下
    发成全角/半角两种码位，不归并就会把同一条消息算成两个身份。
    """
    if text is None:
        return ""
    s = text if isinstance(text, str) else str(text)
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s)
    s = s.translate(_ZERO_WIDTH_TABLE)
    s = _NEWLINE_RE.sub("\n", s)
    s = _HSPACE_RE.sub(" ", s)
    s = _AROUND_NEWLINE_RE.sub("\n", s)
    s = _BLANK_LINES_RE.sub("\n", s)
    return s.strip()


@dataclass(frozen=True)
class UidResult:
    """一条消息的身份判定结果。

    msg_uid        写进 messages.msg_uid 的完整身份（'svr:...' 或 'h1:...'）
    uid_kind       "svr"（有 server_id）| "hash"（纯内容哈希）| "local"（哈希里含源端行 ID）
    identity_version 生成该 uid 的算法 token（对应 messages.identity_version 整数列）
    conflict_hint  身份规则上的已知风险点，空串表示无附加提醒
    """

    msg_uid: str
    uid_kind: str
    identity_version: str
    conflict_hint: str = ""

    @property
    def identity_version_number(self) -> int:
        """整数列口径的版本号（写库时用）。"""
        return IDENTITY_VERSION_NUMBERS[self.identity_version]


def identity_hash_input(
    *,
    group_wx_id,
    sender_wxid,
    ts_ms,
    msg_type,
    content,
    quote_uid="",
    media_content_hash="",
    source_local_id="",
    identity_version=IDENTITY_VERSION,
):
    """返回 §5.3.1-3 的哈希输入数组（顺序 = HASH_INPUT_ORDER）。

    单独暴露这个函数是为了让测试能逐项断言顺序：身份算法的「格式」本身就是契约，
    以前改一个坑位就整库失配过一次，所以宁可把它摊开成可断言的列表。
    """
    return [
        identity_version,
        str(group_wx_id),
        str(sender_wxid),
        int(ts_ms),
        str(msg_type),
        normalize_content(content),
        str(quote_uid),
        str(media_content_hash),
        str(source_local_id),
    ]


def identity_json(payload) -> str:
    """把哈希输入数组序列化成固定的规范化 JSON 文本。

    固定写法：ensure_ascii=False、separators=(",", ":")、sort_keys=False。
    数组顺序已经在 HASH_INPUT_ORDER 里定死，所以 sort_keys 必须关掉——
    打开它也只对 dict 生效，反而会让读者误以为顺序可变。
    """
    return json.dumps(
        payload,
        ensure_ascii=JSON_ENSURE_ASCII,
        separators=JSON_SEPARATORS,
        sort_keys=JSON_SORT_KEYS,
    )


def _positive_int(value):
    """把 server_id 解析成正整数；不是正整数（含 bool、空串、负数、非数字）返回 None。

    bool 必须显式排除：Python 里 True 是 int 的子类，不排除就会把 True 当成 server_id=1。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        n = value
    elif isinstance(value, str) and value.strip().isdigit():
        n = int(value.strip())
    else:
        return None
    if n <= 0 or n > _MAX_SERVER_ID:
        return None
    return n


def make_msg_uid(
    *,
    group_wx_id,
    sender_wxid,
    ts_ms,
    msg_type,
    content,
    quote_uid="",
    media_content_hash="",
    source_local_id="",
    server_id=None,
) -> UidResult:
    """按 §5.3.1 的优先级生成消息身份。

    规则：
      1. server_id 是正整数 -> "svr:<十进制>"（全局稳定，不含群，复用前必须校验 group_scope_id）
      2. 否则按 §5.3.1-3 的规范化 JSON 数组做 sha256 -> "h1:<hex 前 32 位>"
         数组 = [identity_version, group_wx_id, sender_wxid, ts_ms, msg_type,
                 normalized_content, quote_uid, media_content_hash, source_local_id]
         序列化固定为 ensure_ascii=False、separators=(",", ":")、sort_keys=False（见 identity_json）
         群的取值用稳定 wx_group_id，绝不用 group_scope_id（§5.3.1-4：内部自增 ID 不跨库稳定）
         有 source_local_id（如 v3 的 uid）时 uid_kind="local"，否则 "hash"

    §5.3.1-6 的限制（原文口径，不许淡化）：如果没有稳定消息 ID、没有高精度时间、没有可区分
    的消息序号，而两条真实消息的发送者、时间、类型、正文和引用完全相同，那么任何纯内容哈希
    都无法同时保证「重放幂等」和「区分两条真实消息」。此时必须使用源端行 ID、采集序号或
    可持久化的碰撞序号；不得宣称仅靠正文哈希绝对无碰撞——本函数只是把 source_local_id
    放进哈希，使「有源端行 ID」这一前提成立时重放幂等可成立。

    参数：content 传原始正文即可，内部会 normalize_content；调用方不需要先规范化。
    失败语义：group_wx_id 空、msg_type 空、ts_ms 非正整数 -> ValueError（宁可炸也不产出错身份）。
    """
    sid = _positive_int(server_id)
    if sid is not None:
        return UidResult(
            msg_uid=UID_PREFIX_SERVER + str(sid),
            uid_kind="svr",
            identity_version=IDENTITY_VERSION,
            conflict_hint=CONFLICT_HINT_SERVER,
        )

    group = str(group_wx_id or "").strip()
    kind = str(msg_type or "").strip()
    if not group:
        raise ValueError("make_msg_uid: 备用身份必须提供 group_wx_id（§5.3.1-4 用稳定 wx_group_id）")
    if not kind:
        raise ValueError("make_msg_uid: 备用身份必须提供 msg_type（它参与哈希，缺了就不可复算）")
    try:
        ts = int(ts_ms)
    except (TypeError, ValueError) as exc:
        raise ValueError("make_msg_uid: ts_ms 必须是整数毫秒") from exc
    if ts <= 0:
        raise ValueError("make_msg_uid: ts_ms 必须为正整数毫秒，实际 " + str(ts_ms))

    payload = identity_hash_input(
        group_wx_id=group,
        sender_wxid=str(sender_wxid or "").strip(),
        ts_ms=ts,
        msg_type=kind,
        content=content,
        quote_uid=str(quote_uid or ""),
        media_content_hash=str(media_content_hash or ""),
        source_local_id=str(source_local_id or ""),
    )
    digest = hashlib.sha256(identity_json(payload).encode("utf-8")).hexdigest()
    local = str(source_local_id or "").strip()
    return UidResult(
        msg_uid=UID_PREFIX_HASH + digest[:32],
        uid_kind="local" if local else "hash",
        identity_version=IDENTITY_VERSION,
        conflict_hint=CONFLICT_HINT_LOCAL if local else CONFLICT_HINT_HASH,
    )


def _as_int_or_none(value):
    """把作用域 ID 规范化成 int；空/不可解析 -> None（表示「未知」，不是冲突）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def detect_identity_conflict(existing_group_scope_id, new_group_scope_id) -> bool:
    """§5.3.1-2：同一个 server_id（或同一个 msg_uid）落到不同群 -> True。

    调用方在 True 时必须停止自动合并、如实上报身份冲突，不得静默覆盖（见 access.ingest）。
    任一参数为 None（未知，例如记录尚未回读）时返回 False：未知不等于冲突，
    但也不等于一致——这种情况调用方应回读权威库再判定，不要把 False 当成「可以合并」。
    """
    old = _as_int_or_none(existing_group_scope_id)
    new = _as_int_or_none(new_group_scope_id)
    if old is None or new is None:
        return False
    return old != new

