"""账号/群公开查询策略：显式启用、范围、外发限制、配额、版本 epoch 与可核验校验。

设计边界（ADR-033 §6）：
- 独立于旧的 studio_search 精确查询模式；没有保存过策略时默认关闭，不改变旧账号配置。
- 策略按账号保存，明确列出获准的群；每个群在保存时绑定当前账号与群身份（audience）。
- 每次保存或撤销都会递增 version 与 epoch；缓存键包含 owner/群/audience/epoch。
- 执行端对 L1 提议的公开 query 做可验证校验：无法确认私有来源已核验时只返回
  needs_confirmation，不自动外发。
- 本模块只做配置与纯函数校验；网络发送在 public_providers.PolicyChain。

存储：工作库追加表 studio_public_policy（读写时按需创建）。配额计数与查询结果缓存
复用 studio_search_counts / studio_search_cache，并分别使用命名空间计数键和带 policy
epoch 的摘要，旧精确模式的键与数据保持兼容。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
import json
import re
import time
from zoneinfo import ZoneInfo

from ..core.logging import public_text, redact_contacts
from ..storage import worklog

POLICY_FIELDS = frozenset({
    "enabled",
    "rooms",
    "per_turn",
    "daily",
    "timeout_ms",
    "cache_minutes",
    "max_query_chars",
    "allowed_topics",
    "denied_terms",
    "expires_at",
})

FAILURE_TTL = 60
COUNT_PREFIX = "public-policy:"
MAX_EXPIRES_AT = 4102444800

POLICY_DDL = """
CREATE TABLE IF NOT EXISTS studio_public_policy(
  owner TEXT PRIMARY KEY,
  version INTEGER NOT NULL,
  epoch INTEGER NOT NULL,
  settings TEXT NOT NULL,
  updated INTEGER NOT NULL
) WITHOUT ROWID;
"""

_URLISH = re.compile(
    r"(?i)(?:https?|ftp|file|data)://|www\.[a-z0-9]|[a-z0-9-]+\.(?:com|cn|net|org|io|ai|dev|app|gov|edu|co)(?:[/\s]|$)"
)
_CONTACT = re.compile(
    r"(?i)[a-z0-9_.+-]+@[a-z0-9-]+\.[a-z]{2,}|wxid_[a-z0-9_-]+|@chatroom|@openim|\b1[3-9]\d{9}\b|\b\d{17}[\dx]\b"
)
_CREDENTIAL = re.compile(
    r"(?i)(?:\bsk-[a-z0-9_.-]{6,}|\btvly-[a-z0-9_-]{6,}|\bexa_[a-z0-9_-]{6,}"
    r"|\bbearer\s+\S+|\b(?:api[_-]?key|access[_-]?token|password|passwd|secret)"
    r"\s*[:=：]\s*\S+|密钥|密码|凭据)"
)
_GROUP_CHAT = re.compile(
    r"[\r\n\t`]|[「」『』“”\"]|(?:聊天记录|群聊记录|消息记录|以下是群|以下是聊天|转发记录|原文[:：])"
)


def defaults():
    return dict(
        enabled=False,
        rooms=[],
        per_turn=2,
        daily=20,
        timeout_ms=15000,
        cache_minutes=30,
        max_query_chars=80,
        allowed_topics=[],
        denied_terms=[],
        expires_at=0,
    )


def _clock():
    return int(time.time())


def _now(value):
    if value is None:
        return _clock()
    if type(value) is not int or value < 0:
        raise ValueError("时间参数无效。")
    return value


def _day(timestamp):
    return datetime.fromtimestamp(timestamp, ZoneInfo("Asia/Shanghai")).date().isoformat()


def count_key(audience):
    return COUNT_PREFIX + str(audience)


def policy_taken(log, audience, now=None):
    """本群今日在公开查询策略下已预留的外发次数（旧精确模式计数单独保留）。"""
    if log is None or not worklog.exists(log, "studio_search_counts"):
        return 0
    row = log.execute(
        "SELECT taken FROM studio_search_counts WHERE audience=? AND day=?",
        (count_key(audience), _day(_now(now))),
    ).fetchone()
    return row[0] if row else 0


@dataclass(frozen=True)
class PolicySnapshot:
    owner: str
    version: int = 0
    epoch: int = 0
    value: dict | None = None
    audiences: dict | None = None

    def __post_init__(self):
        if self.value is None:
            object.__setattr__(self, "value", defaults())
        if self.audiences is None:
            object.__setattr__(self, "audiences", {})

    @property
    def enabled(self):
        return self.value.get("enabled") is True


def current(log, owner):
    """读取账号策略；表或记录不存在时返回默认关闭、version=epoch=0。"""
    if log is None or not worklog.exists(log, "studio_public_policy"):
        return PolicySnapshot(owner)
    row = log.execute(
        "SELECT version,epoch,settings FROM studio_public_policy WHERE owner=?", (owner,)
    ).fetchone()
    if row is None:
        return PolicySnapshot(owner)
    try:
        body = json.loads(row[2])
        value, audiences = body["value"], body["audiences"]
    except (TypeError, ValueError, KeyError) as exc:
        raise ValueError("公开查询策略数据损坏，请重新保存。") from exc
    if not isinstance(value, dict) or not isinstance(audiences, dict):
        raise ValueError("公开查询策略数据损坏，请重新保存。")
    return PolicySnapshot(owner, int(row[0]), int(row[1]), value, audiences)


def ensure_schema(log):
    log.execute(POLICY_DDL)


def _integer(n, lo, hi):
    return type(n) is int and lo <= n <= hi


def _terms(items, label, limit, keys):
    if not isinstance(items, list) or len(items) > limit:
        raise ValueError(f"{label}最多 {limit} 项。")
    out = []
    for item in items:
        if (
            not isinstance(item, str)
            or item != item.strip()
            or not 2 <= len(item) <= 40
            or not item.isprintable()
            or "\n" in item
            or "\r" in item
            or "\t" in item
            or _URLISH.search(item)
            or _CONTACT.search(item)
            or _CREDENTIAL.search(item)
            or public_text(item, keys) != item
            or redact_contacts(item) != item
        ):
            raise ValueError(f"{label}需为 2 到 40 字的公开主题词，不能含网址、账号或凭据。")
        if any(old.casefold() == item.casefold() for old in out):
            raise ValueError(f"{label}不能重复。")
        out.append(item)
    return out


def normalize(value, world, account, keys=(), *, now=None):
    """校验策略表单并解析授权群的当前 audience；返回 (规范化值, audiences)。"""
    if not isinstance(value, dict) or set(value) != POLICY_FIELDS:
        raise ValueError("公开查询策略字段不完整。")
    enabled = value["enabled"]
    if type(enabled) is not bool:
        raise ValueError("请核对公开查询策略的启用状态。")
    rooms = value["rooms"]
    if (
        not isinstance(rooms, list)
        or len(rooms) > 256
        or any(not _integer(room, 1, 2**63 - 1) for room in rooms)
        or len(set(rooms)) != len(rooms)
    ):
        raise ValueError("请选择明确且不重复的授权群。")
    if not (
        _integer(value["per_turn"], 1, 6)
        and _integer(value["daily"], 1, 10000)
        and _integer(value["timeout_ms"], 1000, 120000)
        and _integer(value["cache_minutes"], 0, 1440)
        and _integer(value["max_query_chars"], 8, 160)
        and _integer(value["expires_at"], 0, MAX_EXPIRES_AT)
    ):
        raise ValueError("请核对每轮次数、每日额度、时限、缓存、字数与有效期。")
    stamp = _now(now)
    if enabled and not rooms:
        raise ValueError("启用公开查询策略前至少明确选择一个群。")
    if enabled and value["expires_at"] and value["expires_at"] <= stamp:
        raise ValueError("有效期必须晚于当前时间。")
    topics = _terms(value["allowed_topics"], "允许主题", 30, keys)
    denied = _terms(value["denied_terms"], "禁止词", 50, keys)
    if any(t.casefold() == d.casefold() for t in topics for d in denied):
        raise ValueError("同一个词不能同时在允许主题与禁止词中。")
    audiences = {}
    for room in rooms:
        _, audience = worklog.identity(world, account, room)
        audiences[str(room)] = audience
    normalized = dict(
        enabled=enabled,
        rooms=list(rooms),
        per_turn=value["per_turn"],
        daily=value["daily"],
        timeout_ms=value["timeout_ms"],
        cache_minutes=value["cache_minutes"],
        max_query_chars=value["max_query_chars"],
        allowed_topics=topics,
        denied_terms=denied,
        expires_at=value["expires_at"],
    )
    return normalized, audiences


def _clear_cache(log, audiences):
    if log is None or not audiences or not worklog.exists(log, "studio_search_cache"):
        return
    for audience in set(audiences):
        log.execute("DELETE FROM studio_search_cache WHERE audience=?", (audience,))


def save(log, world, account, expected, value, keys=(), *, now=None):
    """版本检查后保存策略；任何变更都会递增 epoch 并清掉相关群的旧缓存。"""
    owner = worklog.identity(world, account)
    prior = current(log, owner)
    if type(expected) is not int or expected != prior.version:
        raise worklog.Conflict("公开查询策略已更新，请刷新核对后再保存。")
    normalized, audiences = normalize(value, world, account, keys, now=now)
    stamp = _now(now)
    ensure_schema(log)
    version = prior.version + 1
    epoch = prior.epoch + 1
    _clear_cache(log, tuple(prior.audiences.values()) + tuple(audiences.values()))
    body = worklog.encode(dict(value=normalized, audiences=audiences))
    log.execute(
        """INSERT INTO studio_public_policy(owner,version,epoch,settings,updated)
        VALUES(?,?,?,?,?) ON CONFLICT(owner) DO UPDATE SET version=excluded.version,
        epoch=excluded.epoch,settings=excluded.settings,updated=excluded.updated""",
        (owner, version, epoch, body, stamp),
    )
    return version


def revoke(log, world, account, expected, room=None, *, now=None):
    """立即撤销策略（room 为空撤销全账号，否则只移除指定群）。"""
    owner = worklog.identity(world, account)
    prior = current(log, owner)
    if type(expected) is not int or expected != prior.version:
        raise worklog.Conflict("公开查询策略已更新，请刷新核对后再撤销。")
    if prior.version == 0:
        raise ValueError("尚未设置公开查询策略。")
    value = json.loads(json.dumps(prior.value, ensure_ascii=False))
    audiences = dict(prior.audiences)
    if room is not None:
        if type(room) is not int or room not in value.get("rooms", []):
            raise ValueError("该群不在当前策略范围内。")
        value["rooms"] = [item for item in value["rooms"] if item != room]
        audiences.pop(str(room), None)
        if not value["rooms"]:
            value["enabled"] = False
    else:
        value["enabled"] = False
    ensure_schema(log)
    version = prior.version + 1
    epoch = prior.epoch + 1
    _clear_cache(log, tuple(prior.audiences.values()) + tuple(audiences.values()))
    log.execute(
        """UPDATE studio_public_policy SET version=?,epoch=?,settings=?,updated=? WHERE owner=?""",
        (
            version,
            epoch,
            worklog.encode(dict(value=value, audiences=audiences)),
            _now(now),
            owner,
        ),
    )
    return version


def view(log, world, account, *, now=None):
    owner = worklog.identity(world, account)
    snapshot = current(log, owner)
    stamp = _now(now)
    expires = snapshot.value.get("expires_at", 0)
    return dict(
        version=snapshot.version,
        epoch=snapshot.epoch,
        enabled=snapshot.value.get("enabled") is True,
        value=snapshot.value,
        audiences=dict(snapshot.audiences),
        expired=bool(expires and stamp >= expires),
        today={
            str(room): policy_taken(log, audience, stamp)
            for room, audience in snapshot.audiences.items()
        },
        fields=sorted(POLICY_FIELDS),
        defaults=defaults(),
    )


def cache_digest(owner, room, audience, epoch, query):
    """公开策略缓存键：绑定账号、群、群身份与策略 epoch（撤销/改版即不命中）。"""
    return worklog.digest([
        "public-policy-cache-v1",
        str(owner),
        str(room),
        str(audience),
        int(epoch),
        normalize_query(query),
    ])


def normalize_query(query):
    if not isinstance(query, str):
        return ""
    return " ".join(query.split())


@dataclass(frozen=True)
class PrivateMaterial:
    """执行端掌握但绝不外发的私有材料。complete=False 表示还有来源未核验。

    texts: 近期群聊原文、私有知识片段、人设等可比较文本（不是查询词本身）。
    names: 成员名、昵称、本群名称、已知联系人等身份词。
    other_groups: 其他群的名称或标识，用于阻止跨群内容外发。
    credentials: 已知密钥/令牌原文，命中即拒绝。
    complete: 只有调用方确实核验了全部相关私有来源时才可为 True。
    """

    texts: tuple[str, ...] = ()
    names: tuple[str, ...] = ()
    other_groups: tuple[str, ...] = ()
    credentials: tuple[str, ...] = ()
    complete: bool = False


def _strings(values):
    if values is None:
        return ()
    if isinstance(values, (str, bytes, Mapping)):
        values = (values,)
    out = []
    for value in values:
        if isinstance(value, Mapping):
            value = value.get("text") or value.get("content") or value.get("snippet") or ""
        if isinstance(value, str):
            cleaned = value.strip()
            if cleaned:
                out.append(cleaned)
    return tuple(out)


def collect_material(
    *, texts=(), names=(), other_groups=(), credentials=(), complete=False
):
    """把本轮与私有来源整理成不可变材料；complete 默认 False，调用方须显式确认。"""
    return PrivateMaterial(
        texts=_strings(texts),
        names=_strings(names),
        other_groups=_strings(other_groups),
        credentials=_strings(credentials),
        complete=complete is True,
    )


def _compact(text):
    return re.sub(r"[\W_]+", "", str(text).casefold())


def _contains_private(query, texts):
    compact_query = _compact(query)
    if not compact_query:
        return False
    for raw in texts:
        compact_text = _compact(raw)
        if not compact_text:
            continue
        if len(compact_text) <= len(compact_query):
            if len(compact_text) >= 4 and compact_text in compact_query:
                return True
        elif len(compact_query) >= 6:
            for start in range(0, len(compact_query) - 5):
                if compact_query[start : start + 6] in compact_text:
                    return True
    return False


def _contains_word(query, words, minimum=2):
    folded = query.casefold()
    for word in words:
        term = str(word).strip().casefold()
        if len(term) >= minimum and term in folded:
            return True
    return False


@dataclass(frozen=True)
class Decision:
    allowed: bool
    status: str
    reason: str = ""
    query: str = ""
    requires_confirmation: bool = False

    def to_dict(self):
        return dict(
            allowed=self.allowed,
            status=self.status,
            reason=self.reason,
            requires_confirmation=self.requires_confirmation,
        )


def _reject(status, reason, query=""):
    return Decision(False, status, reason, query)


def check_outbound(query, policy, material=None):
    """纯外发检查：只返回一个最小公开查询词或明确拒绝/待确认。"""
    if not isinstance(policy, Mapping) or not isinstance(query, str):
        return _reject("invalid_query", "查询词必须是文本。")
    clean = normalize_query(query)
    if not clean:
        return _reject("invalid_query", "公开查询词不能为空。")
    if len(query) > 10000:
        return _reject("too_long", "查询文本过长。")
    limit = policy.get("max_query_chars", 80)
    if not _integer(limit, 8, 160):
        return _reject("invalid_policy", "策略字数限制无效。")
    if len(clean) > limit:
        return _reject("too_long", "公开查询词超过策略允许的字数。", clean)
    if _GROUP_CHAT.search(query):
        return _reject("contains_group_chat", "公开查询词不能包含换行、引文或聊天记录片段。", clean)
    if _CONTACT.search(clean):
        return _reject("contains_identity", "公开查询词不能包含账号、联系方式或成员标识。", clean)
    if _URLISH.search(clean):
        return _reject("contains_url", "公开查询词不能包含网址或域名。", clean)
    if _CREDENTIAL.search(clean):
        return _reject("contains_credential", "公开查询词不能包含凭据或密钥样式内容。", clean)
    if len(re.findall(r"[。！？!?]+", clean)) > 2:
        return _reject("not_public_query", "请使用简洁的公开主题短语，不要粘贴整段对话。", clean)
    if any(term.casefold() in clean.casefold() for term in policy.get("denied_terms", [])):
        return _reject("denied_term", "查询词命中策略禁止词。", clean)
    topics = policy.get("allowed_topics", [])
    if topics and not any(term.casefold() in clean.casefold() for term in topics):
        return _reject("topic_not_allowed", "查询词不在策略允许的公开主题范围内。", clean)
    if material is not None and not isinstance(material, PrivateMaterial):
        raise ValueError("私有材料参数类型无效。")
    secrets = material.credentials if material is not None else ()
    raw_query = query.casefold()
    for secret in secrets:
        if secret and (secret.casefold() in raw_query or secret.casefold() in clean.casefold()):
            return _reject("contains_credential", "查询词包含已知凭据，已阻止外发。", clean)
    if material is not None:
        if _contains_word(clean, material.other_groups):
            return _reject("cross_group", "查询词引用了其他群的信息。", clean)
        if _contains_word(clean, material.names):
            return _reject("contains_identity", "查询词包含成员或本群身份信息。", clean)
        if _contains_private(clean, material.texts):
            return _reject("contains_private_fragment", "查询词与群聊原文或私有材料重合。", clean)
    if material is None or material.complete is not True:
        return Decision(
            False,
            "needs_confirmation",
            "尚未核验全部私有来源，需要管理员确认后才能外发。",
            clean,
            True,
        )
    return Decision(True, "allowed", "公开查询符合策略与可核验外发限制。", clean, False)


def validate_proposal(snapshot, query, *, owner, room, audience, material=None, now=None):
    """执行端权威校验：账号/群范围、启用/到期、epoch 与查询词外发检查。"""
    if snapshot is None or not isinstance(snapshot, PolicySnapshot):
        return _reject("policy_disabled", "未配置公开查询策略，默认不外发。")
    if snapshot.owner != owner:
        return _reject("not_in_scope", "公开查询策略不属于当前账号。")
    if not snapshot.enabled:
        return _reject("policy_disabled", "公开查询策略未启用，默认不外发。")
    if not _integer(snapshot.epoch, 1, 2**63 - 1) or not _integer(snapshot.version, 1, 2**63 - 1):
        return _reject("invalid_policy", "公开查询策略版本无效。")
    rooms = snapshot.value.get("rooms", [])
    if not isinstance(rooms, list) or room not in rooms:
        if isinstance(rooms, list) and rooms:
            return _reject("cross_group", "当前群不在公开查询策略的授权范围内。")
        return _reject("not_in_scope", "当前群不在公开查询策略的授权范围内。")
    if snapshot.audiences.get(str(room)) != audience:
        return _reject("not_in_scope", "当前群身份与策略绑定的身份不一致。")
    expires = snapshot.value.get("expires_at", 0)
    stamp = _now(now)
    if _integer(expires, 1, MAX_EXPIRES_AT) and stamp >= expires:
        return _reject("expired", "公开查询策略已过期。")
    return check_outbound(query, snapshot.value, material)
