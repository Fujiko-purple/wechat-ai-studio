"""access.wechat_io · v3 消息库只读接入（行映射 + 游标式批量读取）。

状态：M0 实现（W4 分片 A）。只读 v3；不实现任何发送通道。

职责：
- map_v3_row(row, group_scope_id=...)：把 v3 messages 一行映射成 messages 表可写的规范化字典
- V3MessageSource(path)：以 sqlite URI mode=ro + PRAGMA query_only=1 打开 v3，
  iter_since(...) 按 ts、uid 升序逐批 yield（游标式，不把 9 万行 load 进内存）
- derive_ts_ms(...)：v3 的 ts 是整数秒，必须 ×1000；bot/botimg 行的 uid 里带毫秒，可补回精度

不做：
- 不写 v3：不执行任何 INSERT/UPDATE/DELETE/DDL，也不替 v3 做迁移（AGENTS 铁律 1）
- 不实现发送：本构建里不存在发送能力，连开关都不留（见 access.sender_safety）
- 不做去重、不写库、不判定身份冲突：那是 access.ingest 的事
- 不把整表读进内存，也不在只读连接上开写事务

契约：docs/contracts/access-event.md；母文档 §5.3.1、§17.1；docs/contracts/database-schema.md §2.3
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from wxbot_studio.access import media
from wxbot_studio.access.normalize import IDENTITY_VERSION_NUMBER, make_msg_uid, normalize_content

#: v3 messages 的列顺序（母文档 §5.8 / STATE.md §8.2 实测）。
#: 行可以作为 tuple、sqlite3.Row 或 Mapping 传入，tuple 一律按这个顺序解释。
V3_COLUMNS = (
    "group_id",
    "uid",
    "ts",
    "sender",
    "speaker",
    "content",
    "is_own",
    "created_at",
    "request_id",
)

#: 大于这个阈值就认为「这个时间戳已经是毫秒」。
#: 按秒理解要等到公元 5138 年才可能达到，因此不会误判真实数据。
MS_THRESHOLD = 10 ** 11

#: 这些 uid 前缀里嵌了毫秒时间戳：bot:<group>:<ts_ms> / botimg:<group>:<ts_ms>:<seq>。
#: v3 的 ts 列只有秒，对这两类行读 uid 能补回真实毫秒精度。
UID_PREFIXES_WITH_MS = ("bot", "botimg")
#: 这些 uid 前缀里嵌了群 wxid：m:<group>:<ts>:<sender>:<hash8> 等。
UID_PREFIXES_WITH_GROUP = ("m", "bot", "botimg")

PARSE_VERSION = 1

#: 映射出来的字典键 = messages 表列（database-schema.md §2.3）+ 若干诊断键。
#: ingest 只取 MESSAGE_COLUMNS 里的键，其余（identity_notes / uid_kind）不落库。
MESSAGE_COLUMNS = (
    "msg_uid",
    "server_id",
    "group_scope_id",
    "sender_wxid",
    "sender_name",
    "msg_type",
    "content",
    "raw_payload",
    "media_meta_json",
    "quote_uid",
    "ts_ms",
    "parse_version",
    "identity_version",
    "source_local_id",
    "created_at",
)


def default_v3_db_path() -> Path:
    """按仓库约定推出 v3 真库位置（../wechat-ai-bot-v3/data/bot.db）。只是约定，不做存在性保证。"""
    repo_root = Path(__file__).resolve().parents[3]
    return repo_root.parent / "wechat-ai-bot-v3" / "data" / "bot.db"


def _row_get(row, name: str):
    """从 tuple / sqlite3.Row / Mapping 里按列名取一个值。"""
    if isinstance(row, Mapping):
        return row[name]
    if hasattr(row, "keys"):  # sqlite3.Row
        keys = row.keys()
        if name not in keys:
            raise KeyError("v3 行缺少列 " + name + "，实际有 " + ", ".join(keys))
        return row[name]
    index = V3_COLUMNS.index(name)
    return row[index]


def uid_embedded_ms(uid):
    """从 bot/botimg uid 里取毫秒时间戳；取不到返回 None。

    v3 的 uid 形如 bot:90000001@chatroom:1789842096831（3 段）与
    botimg:90000001@chatroom:1791132910068:0（4 段），第 3 段是毫秒。
    群 wxid 本身不含冒号，所以按冒号切是安全的。
    """
    parts = str(uid or "").split(":")
    if len(parts) < 3:
        return None
    if parts[0] not in UID_PREFIXES_WITH_MS:
        return None
    stamp = parts[2].strip()
    if not stamp.isdigit():
        return None
    value = int(stamp)
    return value if value >= MS_THRESHOLD else None


def derive_ts_ms(ts, uid="") -> tuple[int, str]:
    """把 v3 的 ts 换算成毫秒，返回 (ts_ms, note)。

    为什么不能一律 ts*1000：
      - v3 messages.ts 是整数秒（实测 1756172788..1796835619）；直接当毫秒会得到 1970 年。
      - bot / botimg 的 uid 里带的是毫秒，且 ts = floor(ms/1000)。对这两类行取 uid 里的毫秒，
        能保住同一秒内多条回复的真实顺序（否则会被压成同一时刻）。
      - 若 uid 里的毫秒与 ts 列不吻合（floor(ms/1000) != ts），说明两者来自不同写入路径，
        此时以 ts 列为准并回一条 note，不猜。
      - 防御性判断「ts 已经是毫秒」：个别写入者会把毫秒塞进 ts，阈值见 MS_THRESHOLD。

    note 取值："ts_ms_from_uid" / "ts_ms_from_seconds" / "ts_already_ms" / "uid_ms_vs_ts_mismatch"
    """
    try:
        raw = int(ts)
    except (TypeError, ValueError) as exc:
        raise ValueError("v3 的 ts 必须是整数（秒），实际 " + repr(ts)) from exc
    if raw <= 0:
        raise ValueError("v3 的 ts 必须为正整数，实际 " + str(ts))
    if raw >= MS_THRESHOLD:
        return raw, "ts_already_ms"
    seconds_ms = raw * 1000
    embedded = uid_embedded_ms(uid)
    if embedded is None:
        return seconds_ms, "ts_ms_from_seconds"
    if embedded // 1000 != raw:
        return seconds_ms, "uid_ms_vs_ts_mismatch"
    return embedded, "ts_ms_from_uid"


def _uid_group(uid):
    """从 m/bot/botimg 三类 uid 里取群 wxid；取不到返回 None。"""
    parts = str(uid or "").split(":")
    if len(parts) < 2 or parts[0] not in UID_PREFIXES_WITH_GROUP:
        return None
    return parts[1] or None


def _epoch_s_to_iso(ts_s, *, fallback_ms) -> str:
    """v3 的 created_at（整数秒）转 ISO-8601 UTC 字符串；非正数回落到消息时间。

    为什么用源端 created_at 而不是摄入时刻：messages.created_at 记录「这条消息在权威库
    诞生」的时间；用源端时间才能在回放/迁移后保持可解释。
    """
    raw = int(ts_s or 0)
    if raw <= 0:
        value_ms = int(fallback_ms)
    elif raw >= MS_THRESHOLD:
        value_ms = raw
    else:
        value_ms = raw * 1000
    return datetime.fromtimestamp(value_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def map_v3_row(row, *, group_scope_id) -> dict:
    """把 v3 messages 一行映射成 messages 表可写的规范化字典。

    映射口径：
    - msg_uid：调 normalize.make_msg_uid；群用 group_wx_id（不是 group_scope_id，§5.3.1-4），
      source_local_id = v3 的 uid（§5.3.1-5：有稳定源端行 ID 就必须参与备用身份）
    - server_id：v3 没有 server_id（实测），恒为 None，因此永远走 §5.3.1-3 的备用身份
    - ts_ms：见 derive_ts_ms（秒 ×1000；bot/botimg 从 uid 补回毫秒）
    - sender_name：speaker（群昵称/展示名）优先，空则退回 sender（wxid）
    - sender_wxid：sender 原样；v3 有 7 行 sender 是空串，照实保留空串，不改写
    - content：存规范化正文，使「只凭权威库一行就能重算 msg_uid」成立；原始正文不另存
    - msg_type：媒体类型（见 access.media），非媒体为 "text"
    - media_meta_json：只记元数据、不复制字节（§5.3.2）
    - quote_uid：恒为 ""——v3 没有引用 uid，引用只以内联文本形式存在于正文里
    - raw_payload：只存溯源元数据（v3 群/uid/ts/created_at/request_id），不存正文（见 G5）
    - created_at：由 v3 的 created_at（秒）转 ISO-8601 UTC
    额外键 identity_notes（映射过程中的可疑点）与 uid_kind 仅供诊断，不落库。
    """
    gid = str(_row_get(row, "group_id") or "").strip()
    uid = str(_row_get(row, "uid") or "").strip()
    if not gid:
        raise ValueError("v3 行的 group_id 为空，无法映射：" + repr(uid))
    if not uid:
        raise ValueError("v3 行的 uid 为空（v3 表有 UNIQUE(group_id, uid)，空 uid 不可接受）")
    scope_id = int(group_scope_id)
    if scope_id <= 0:
        raise ValueError("group_scope_id 必须是正整数，实际 " + repr(group_scope_id))

    ts_ms, ts_note = derive_ts_ms(_row_get(row, "ts"), uid)
    sender = str(_row_get(row, "sender") or "").strip()
    speaker = str(_row_get(row, "speaker") or "").strip()
    content = normalize_content(_row_get(row, "content"))
    is_own = 1 if int(_row_get(row, "is_own") or 0) else 0

    media_meta = media.build_media_meta(content, msg_type="")
    msg_type = media_meta["kind"] or "text"
    media_meta = media.build_media_meta(content, msg_type=msg_type)

    identity = make_msg_uid(
        group_wx_id=gid,
        sender_wxid=sender,
        ts_ms=ts_ms,
        msg_type=msg_type,
        content=content,
        quote_uid="",
        media_content_hash="",
        source_local_id=uid,
        server_id=None,
    )

    notes = [ts_note]
    uid_group = _uid_group(uid)
    if uid_group is not None and uid_group != gid:
        # uid 内嵌群与 group_id 列不一致：身份哈希按列取值（列是权威），但必须留痕。
        notes.append("uid_group_mismatch:" + uid_group)

    raw_payload = json.dumps(
        {
            "source": "wechat-ai-bot-v3",
            "v3_group_id": gid,
            "v3_uid": uid,
            "v3_ts": int(_row_get(row, "ts")),
            "v3_created_at": int(_row_get(row, "created_at") or 0),
            "v3_request_id": str(_row_get(row, "request_id") or ""),
            "v3_is_own": is_own,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )

    return {
        "msg_uid": identity.msg_uid,
        "server_id": None,
        "group_scope_id": scope_id,
        "sender_wxid": sender,
        "sender_name": speaker or sender,
        "msg_type": msg_type,
        "content": content,
        "raw_payload": raw_payload,
        "media_meta_json": json.dumps(media_meta, ensure_ascii=False, sort_keys=True),
        "quote_uid": "",
        "ts_ms": ts_ms,
        "parse_version": PARSE_VERSION,
        "identity_version": IDENTITY_VERSION_NUMBER,
        "source_local_id": uid,
        "created_at": _epoch_s_to_iso(_row_get(row, "created_at"), fallback_ms=ts_ms),
        "identity_notes": notes,
        "uid_kind": identity.uid_kind,
    }


class V3MessageSource:
    """v3 消息库的只读游标源。

    状态：M0 实现（W4 分片 A）。仅接入，不含任何写路径。

    职责：
    - 以 sqlite URI mode=ro 打开（文件级只读）+ PRAGMA query_only=1（连接级只读）双保险
    - iter_since(after_ts_s, group_id=..., batch=..., limit=...)：按 (ts, uid) 升序逐批 yield
    - close()：释放连接（幂等）

    不做：
    - 不写 v3（任何 INSERT/UPDATE/DELETE/DDL 都被 mode=ro + query_only 挡住）
    - 不加载全表：每批最多 batch 行，靠 (ts, uid) 键集翻页
    - 不缓存结果、不改 v3 的 WAL 设置

    契约：母文档 §17.1（v3 只读）；docs/contracts/access-event.md
    """

    _SELECT = (
        "SELECT group_id, uid, ts, sender, speaker, content, is_own, created_at, request_id"
        " FROM messages"
    )

    def __init__(self, path=None, *, busy_timeout_ms=5000):
        """打开只读连接并自检不可写性。路径不存在抛带路径的 FileNotFoundError。"""
        p = Path(path) if path is not None else default_v3_db_path()
        if not p.is_file():
            raise FileNotFoundError(
                "v3 消息库不存在：" + str(p) + "（本模块只读接入，不会替你建库或迁移）"
            )
        self.path = p.resolve()
        self._closed = False
        uri = self.path.as_uri() + "?mode=ro"
        self.conn = sqlite3.connect(
            uri, uri=True, isolation_level=None, timeout=int(busy_timeout_ms) / 1000.0
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout = " + str(int(busy_timeout_ms)))
        # query_only=1 是连接级锁：即使将来有人换成可写 URI，这个连接也不接受写入。
        self.conn.execute("PRAGMA query_only = 1")
        self.readonly_report = self._verify_readonly()

    # ------------------------------------------------------------------
    # 只读自检
    # ------------------------------------------------------------------
    def _verify_readonly(self) -> dict:
        """自检：URI 用的是 mode=ro，且 PRAGMA query_only 确实为 1。

        为什么不在打开时做一次「写操作失败探测」：那需要在 v3 文件上真的发一条写语句。
        虽然 mode=ro + query_only 会挡住，但万一两者同时失效就会污染 v3（铁律 1）。
        改为断言「两个只读开关都在位」，把写失败探测交给 assert_cannot_write() 显式调用。
        """
        query_only = int(self.conn.execute("PRAGMA query_only").fetchone()[0])
        if query_only != 1:
            self.close()
            raise RuntimeError("v3 只读打开失败：PRAGMA query_only 不为 1，拒绝继续")
        return {"uri_mode": "ro", "query_only": query_only, "path": str(self.path)}

    def assert_cannot_write(self):
        """显式验证「写操作会失败」：发一条必然被拒的 DDL 并断言它抛异常。

        只用于测试与自检。mode=ro 与 query_only=1 同时生效时这条语句只会报错、不落任何东西；
        若真的写成功了，说明只读保护已破，立刻抛错停止接入（而不是继续读一个被我们改过的库）。
        """
        try:
            self.conn.execute("CREATE TABLE __wxbot_readonly_probe(x)")
        except sqlite3.Error as exc:
            return type(exc).__name__
        raise RuntimeError("v3 连接居然可写：只读保护失效，立即停止接入")

    # ------------------------------------------------------------------
    # 游标读取
    # ------------------------------------------------------------------
    def iter_since(self, after_ts_s, *, group_id=None, batch=500, limit=None, after_uid=None):
        """从水位 after_ts_s 起按 (ts, uid) 升序逐批 yield 行字典。

        水位语义（可重入靠它保证）：
        - after_uid=None：只要 ts > after_ts_s 的行（秒级严格前进）
        - after_uid=""：从 after_ts_s 这一秒的开头重放（ts = after_ts_s 且 uid > ""）
        - after_uid=<uid>：从 (after_ts_s, after_uid) 之后继续，同秒内不重复、不遗漏
        因为 ingest 按 msg_uid 幂等，宁可重放一秒也不要漏——默认严格前进是为了让「重放」安全。

        batch 是每批行数（每批 yield 一个 list）；limit 是本轮总行数上限。
        """
        batch = int(batch)
        if batch <= 0:
            raise ValueError("batch 必须为正整数")
        if limit is not None:
            limit = int(limit)
            if limit < 0:
                raise ValueError("limit 不能为负数")
        cur_ts = int(after_ts_s)
        cur_uid = "" if after_uid is None else str(after_uid)
        inclusive = after_uid is not None
        yielded = 0
        while True:
            take = batch if limit is None else min(batch, limit - yielded)
            if take <= 0:
                return
            sql = self._SELECT + self._where(cur_ts, cur_uid, inclusive, group_id)
            params = self._params(cur_ts, cur_uid, inclusive, group_id, take)
            rows = self.conn.execute(sql, params).fetchall()
            if not rows:
                return
            chunk = [dict(r) for r in rows]
            yield chunk
            yielded += len(chunk)
            last = chunk[-1]
            cur_ts = int(last["ts"])
            cur_uid = str(last["uid"])
            inclusive = True
            if len(chunk) < take:
                return

    @staticmethod
    def _where(cur_ts, cur_uid, inclusive, group_id) -> str:
        """(ts, uid) 键集翻页：先按秒推进，同秒内按 uid 推进。"""
        clause = " WHERE (ts > ? OR (ts = ? AND uid > ?))" if inclusive else " WHERE ts > ?"
        if group_id is not None:
            clause += " AND group_id = ?"
        # uid 作为次级排序键，保证同一秒内的多条消息顺序稳定（游标可重入的前提）。
        return clause + " ORDER BY ts ASC, uid ASC LIMIT ?"

    @staticmethod
    def _params(cur_ts, cur_uid, inclusive, group_id, take) -> tuple:
        params = [cur_ts, cur_ts, cur_uid] if inclusive else [cur_ts]
        if group_id is not None:
            params.append(str(group_id))
        params.append(int(take))
        return tuple(params)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def close(self):
        """关闭连接（幂等）。"""
        if getattr(self, "conn", None) is not None:
            try:
                self.conn.close()
            finally:
                self.conn = None
                self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

