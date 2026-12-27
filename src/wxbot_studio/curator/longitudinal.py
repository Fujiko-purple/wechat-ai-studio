"""W4 长期治理辅助：按版本/权限/时间识别未处理与过期稿，以及成员动态的时效、更正和反例试验。

本模块是纯函数库，不连接正式库、不写数据。宿主负责只装入当前授权范围内的快照；
同一 item_id 在不同 scope 中绝不合并，成员事件以显式身份摘要和群边界绑定，不用显示名匹配。
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .programs import canonical_json

COVERAGE_SCHEMA = "w4.longitudinal.coverage.v1"
TIMELINE_SCHEMA = "w4.member_timeline.v1"
CLAIM_TRIAL_SCHEMA = "w4.member_claim_trial.v1"
_DISALLOWED_CONTROL = frozenset(chr(code) for code in range(32)) | {"\x7f"}


class LongitudinalError(ValueError):
    """长期治理快照或试验参数不符合契约。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


def _nonneg_int(value: Any, name: str, *, positive: bool = False) -> int:
    if type(value) is not int or value < (1 if positive else 0) or value >= 2**63:
        raise LongitudinalError("invalid_time", f"{name} 必须为非负整数毫秒" if not positive else f"{name} 必须为正整数")
    return value


def _identifier(value: Any, name: str) -> str | int:
    if type(value) is int and 0 <= value < 2**63:
        return value
    if (
        isinstance(value, str) and 1 <= len(value) <= 160 and value == value.strip()
        and not any(char in _DISALLOWED_CONTROL for char in value)
    ):
        return value
    raise LongitudinalError("invalid_identifier", f"{name} 必须为非负整数或 1 至 160 字的无首尾空白标识")


def _id_key(value: str | int) -> tuple[str, Any]:
    return ("i", value) if type(value) is int else ("s", value)


def _scope_key(scope_id: str | int) -> tuple[str, Any]:
    return _id_key(scope_id)


def _sort_key(scope_id: str | int, item_id: str | int) -> tuple[str, str]:
    return canonical_json(scope_id), canonical_json(item_id)


def _finite_text(value: Any, name: str, minimum: int, maximum: int, *, multiline: bool = False) -> str:
    if not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum:
        raise LongitudinalError("invalid_text", f"{name} 必须为 {minimum} 至 {maximum} 字的文本")
    bad = any(
        char in _DISALLOWED_CONTROL and not (multiline and char in "\n\t")
        for char in value
    )
    if bad:
        raise LongitudinalError("invalid_text", f"{name} 含不可用控制字符")
    return value.strip()


def _digest(value: Any, name: str) -> str:
    if (
        not isinstance(value, str) or not 1 <= len(value.strip()) <= 200
        or any(char in _DISALLOWED_CONTROL or char == "\x00" or char.isspace() for char in value)
    ):
        raise LongitudinalError("invalid_digest", f"{name} 必须为 1 至 200 字非空白摘要")
    return value


def _version(value: Any, name: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 80 or any(char in _DISALLOWED_CONTROL or char == "\x00" for char in value):
        raise LongitudinalError("invalid_version", f"{name} 必须为 1 至 80 字版本文本")
    return value.strip()


def _string_refs(values: Any, name: str, *, maximum: int = 40) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)) or len(values) > maximum:
        raise LongitudinalError("invalid_refs", f"{name} 必须为至多 {maximum} 项的引用数组")
    result: list[str] = []
    for value in values:
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 200 or any(ch in _DISALLOWED_CONTROL or ch == "\x00" for ch in value):
            raise LongitudinalError("invalid_refs", f"{name} 含无效引用")
        result.append(value.strip())
    return tuple(result)


def _optional_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise LongitudinalError("invalid_flag", f"{name} 必须为布尔值")
    return value


# ================================================================ A. 长期治理覆盖


@dataclass(frozen=True)
class ContentItem:
    item_id: str | int
    scope_id: str | int
    content_version: str
    content_digest: str
    updated_at_ms: int
    permission_digest: str
    readable: bool = True
    removed_at_ms: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "item_id", _identifier(self.item_id, "item_id"))
        object.__setattr__(self, "scope_id", _identifier(self.scope_id, "scope_id"))
        object.__setattr__(self, "content_version", _version(self.content_version, "content_version"))
        object.__setattr__(self, "content_digest", _digest(self.content_digest, "content_digest"))
        object.__setattr__(self, "updated_at_ms", _nonneg_int(self.updated_at_ms, "updated_at_ms"))
        object.__setattr__(self, "permission_digest", _digest(self.permission_digest, "permission_digest"))
        _optional_bool(self.readable, "readable")
        if self.removed_at_ms is not None:
            object.__setattr__(self, "removed_at_ms", _nonneg_int(self.removed_at_ms, "removed_at_ms"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id, "scope_id": self.scope_id,
            "content_version": self.content_version, "content_digest": self.content_digest,
            "updated_at_ms": self.updated_at_ms, "permission_digest": self.permission_digest,
            "readable": self.readable, "removed_at_ms": self.removed_at_ms,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ContentItem":
        allowed = {"item_id", "scope_id", "content_version", "content_digest", "updated_at_ms",
                   "permission_digest", "readable", "removed_at_ms"}
        required = {"item_id", "scope_id", "content_version", "content_digest", "updated_at_ms", "permission_digest"}
        if not isinstance(value, Mapping) or not required <= set(value) or set(value) - allowed:
            raise LongitudinalError("invalid_item", "内容项字段不符合契约")
        return cls(
            item_id=value["item_id"], scope_id=value["scope_id"],
            content_version=value["content_version"], content_digest=value["content_digest"],
            updated_at_ms=value["updated_at_ms"], permission_digest=value["permission_digest"],
            readable=value.get("readable", True), removed_at_ms=value.get("removed_at_ms"),
        )


@dataclass(frozen=True)
class ReviewReceipt:
    receipt_id: str
    scope_id: str | int
    item_id: str | int
    content_version: str
    content_digest: str
    permission_digest: str
    reviewed_at_ms: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "receipt_id", _identifier(self.receipt_id, "receipt_id"))
        object.__setattr__(self, "scope_id", _identifier(self.scope_id, "scope_id"))
        object.__setattr__(self, "item_id", _identifier(self.item_id, "item_id"))
        object.__setattr__(self, "content_version", _version(self.content_version, "content_version"))
        object.__setattr__(self, "content_digest", _digest(self.content_digest, "content_digest"))
        object.__setattr__(self, "permission_digest", _digest(self.permission_digest, "permission_digest"))
        object.__setattr__(self, "reviewed_at_ms", _nonneg_int(self.reviewed_at_ms, "reviewed_at_ms"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id, "scope_id": self.scope_id, "item_id": self.item_id,
            "content_version": self.content_version, "content_digest": self.content_digest,
            "permission_digest": self.permission_digest, "reviewed_at_ms": self.reviewed_at_ms,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ReviewReceipt":
        fields = {"receipt_id", "scope_id", "item_id", "content_version", "content_digest",
                  "permission_digest", "reviewed_at_ms"}
        if not isinstance(value, Mapping) or set(value) != fields:
            raise LongitudinalError("invalid_receipt", "核对回执字段不符合契约")
        return cls(**{key: value[key] for key in fields})


_DRAFT_STATUSES = ("open", "submitted", "applied", "discarded")
_ACTIVE_DRAFT_STATUSES = ("open", "submitted")


@dataclass(frozen=True)
class WorkDraft:
    draft_id: str
    scope_id: str | int
    item_id: str | int
    basis_version: str
    basis_digest: str
    permission_digest: str
    created_at_ms: int
    status: str = "open"
    expires_at_ms: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "draft_id", _identifier(self.draft_id, "draft_id"))
        object.__setattr__(self, "scope_id", _identifier(self.scope_id, "scope_id"))
        object.__setattr__(self, "item_id", _identifier(self.item_id, "item_id"))
        object.__setattr__(self, "basis_version", _version(self.basis_version, "basis_version"))
        object.__setattr__(self, "basis_digest", _digest(self.basis_digest, "basis_digest"))
        object.__setattr__(self, "permission_digest", _digest(self.permission_digest, "permission_digest"))
        object.__setattr__(self, "created_at_ms", _nonneg_int(self.created_at_ms, "created_at_ms"))
        if self.status not in _DRAFT_STATUSES:
            raise LongitudinalError("invalid_draft_status", "工作稿状态无效")
        if self.expires_at_ms is not None:
            object.__setattr__(self, "expires_at_ms", _nonneg_int(self.expires_at_ms, "expires_at_ms"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "draft_id": self.draft_id, "scope_id": self.scope_id, "item_id": self.item_id,
            "basis_version": self.basis_version, "basis_digest": self.basis_digest,
            "permission_digest": self.permission_digest, "created_at_ms": self.created_at_ms,
            "status": self.status, "expires_at_ms": self.expires_at_ms,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "WorkDraft":
        allowed = {"draft_id", "scope_id", "item_id", "basis_version", "basis_digest",
                   "permission_digest", "created_at_ms", "status", "expires_at_ms"}
        required = {"draft_id", "scope_id", "item_id", "basis_version", "basis_digest",
                    "permission_digest", "created_at_ms"}
        if not isinstance(value, Mapping) or not required <= set(value) or set(value) - allowed:
            raise LongitudinalError("invalid_draft", "工作稿字段不符合契约")
        return cls(
            draft_id=value["draft_id"], scope_id=value["scope_id"], item_id=value["item_id"],
            basis_version=value["basis_version"], basis_digest=value["basis_digest"],
            permission_digest=value["permission_digest"], created_at_ms=value["created_at_ms"],
            status=value.get("status", "open"), expires_at_ms=value.get("expires_at_ms"),
        )


@dataclass(frozen=True)
class DisputeMark:
    dispute_id: str
    scope_id: str | int
    item_id: str | int
    content_version: str
    content_digest: str
    status: str = "open"
    opened_at_ms: int = 0
    resolved_at_ms: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "dispute_id", _identifier(self.dispute_id, "dispute_id"))
        object.__setattr__(self, "scope_id", _identifier(self.scope_id, "scope_id"))
        object.__setattr__(self, "item_id", _identifier(self.item_id, "item_id"))
        object.__setattr__(self, "content_version", _version(self.content_version, "content_version"))
        object.__setattr__(self, "content_digest", _digest(self.content_digest, "content_digest"))
        if self.status not in ("open", "resolved"):
            raise LongitudinalError("invalid_dispute_status", "分歧状态必须为 open 或 resolved")
        object.__setattr__(self, "opened_at_ms", _nonneg_int(self.opened_at_ms, "opened_at_ms"))
        if self.status == "resolved":
            if self.resolved_at_ms is None:
                raise LongitudinalError("invalid_dispute_time", "已解决分歧必须提供 resolved_at_ms")
            object.__setattr__(self, "resolved_at_ms", _nonneg_int(self.resolved_at_ms, "resolved_at_ms"))
            if self.resolved_at_ms < self.opened_at_ms:
                raise LongitudinalError("invalid_dispute_time", "resolved_at_ms 不能早于 opened_at_ms")
        elif self.resolved_at_ms is not None:
            raise LongitudinalError("invalid_dispute_time", "未解决分歧不能带 resolved_at_ms")

    def to_dict(self) -> dict[str, Any]:
        return {
            "dispute_id": self.dispute_id, "scope_id": self.scope_id, "item_id": self.item_id,
            "content_version": self.content_version, "content_digest": self.content_digest,
            "status": self.status, "opened_at_ms": self.opened_at_ms, "resolved_at_ms": self.resolved_at_ms,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "DisputeMark":
        allowed = {"dispute_id", "scope_id", "item_id", "content_version", "content_digest",
                   "status", "opened_at_ms", "resolved_at_ms"}
        required = {"dispute_id", "scope_id", "item_id", "content_version", "content_digest"}
        if not isinstance(value, Mapping) or not required <= set(value) or set(value) - allowed:
            raise LongitudinalError("invalid_dispute", "分歧标记字段不符合契约")
        return cls(
            dispute_id=value["dispute_id"], scope_id=value["scope_id"], item_id=value["item_id"],
            content_version=value["content_version"], content_digest=value["content_digest"],
            status=value.get("status", "open"), opened_at_ms=value.get("opened_at_ms", 0),
            resolved_at_ms=value.get("resolved_at_ms"),
        )


def _coerce(cls: type, value: Any, label: str) -> Any:
    if isinstance(value, cls):
        return value
    if isinstance(value, Mapping):
        return cls.from_dict(value)
    raise LongitudinalError("invalid_record", f"{label} 必须为 {cls.__name__} 或映射")


def analyze_longitudinal_coverage(
    items: Sequence[ContentItem | Mapping[str, Any]],
    receipts: Sequence[ReviewReceipt | Mapping[str, Any]] = (),
    drafts: Sequence[WorkDraft | Mapping[str, Any]] = (),
    disputes: Sequence[DisputeMark | Mapping[str, Any]] = (),
    *,
    as_of_ms: int,
) -> dict[str, Any]:
    """以 as_of_ms 为观察时刻，只生成待办/变化/分歧/过期工作稿报告，不自动写库。

    - 内容/权限/时间：只有 review 回执覆盖当前内容版本、摘要与权限摘要且已到达观察时刻，
      才视为已处理；未来回执、未来版本不会掩盖当前待办。
    - 工作稿：basis 与当前内容或权限不同、已过期、或目标不可用，都会列为 stale 并给明确原因。
    - 分歧：以同一 scope 和当前内容版本为有效；内容变化后的旧分歧保留为 stale_basis 待重评。
    """
    _nonneg_int(as_of_ms, "as_of_ms")
    item_map: dict[tuple[tuple[str, Any], tuple[str, Any]], ContentItem] = {}
    future_items = 0
    available: dict[tuple[tuple[str, Any], tuple[str, Any]], ContentItem] = {}
    for raw in items:
        item = _coerce(ContentItem, raw, "items")
        key = (_scope_key(item.scope_id), _id_key(item.item_id))
        if key in item_map:
            raise LongitudinalError("duplicate_item", "同一 scope 中 item_id 不得重复")
        item_map[key] = item
        if item.updated_at_ms > as_of_ms:
            future_items += 1
            continue
        if not item.readable:
            continue
        if item.removed_at_ms is not None and item.removed_at_ms <= as_of_ms:
            continue
        available[key] = item

    receipt_ids: set[tuple[str, Any]] = set()
    latest_receipts: dict[tuple[tuple[str, Any], tuple[str, Any]], ReviewReceipt] = {}
    future_receipts = 0
    for raw in receipts:
        receipt = _coerce(ReviewReceipt, raw, "receipts")
        rid = _id_key(receipt.receipt_id)
        if rid in receipt_ids:
            raise LongitudinalError("duplicate_receipt", "receipt_id 不得重复")
        receipt_ids.add(rid)
        if receipt.reviewed_at_ms > as_of_ms:
            future_receipts += 1
            continue
        key = (_scope_key(receipt.scope_id), _id_key(receipt.item_id))
        previous = latest_receipts.get(key)
        if previous is None or (receipt.reviewed_at_ms, canonical_json(receipt.receipt_id)) > (
            previous.reviewed_at_ms, canonical_json(previous.receipt_id)
        ):
            latest_receipts[key] = receipt

    draft_ids: set[tuple[str, Any]] = set()
    fresh_by_key: dict[tuple[tuple[str, Any], tuple[str, Any]], list[WorkDraft]] = defaultdict(list)
    stale_drafts: list[dict[str, Any]] = []
    fresh_drafts: list[dict[str, Any]] = []
    active_draft_count = 0
    for raw in drafts:
        draft = _coerce(WorkDraft, raw, "drafts")
        did = _id_key(draft.draft_id)
        if did in draft_ids:
            raise LongitudinalError("duplicate_draft", "draft_id 不得重复")
        draft_ids.add(did)
        if draft.status not in _ACTIVE_DRAFT_STATUSES:
            continue
        active_draft_count += 1
        key = (_scope_key(draft.scope_id), _id_key(draft.item_id))
        current = available.get(key)
        reasons: list[str] = []
        if current is None:
            reasons.append("item_unavailable")
        if draft.created_at_ms > as_of_ms:
            reasons.append("not_yet_valid")
        if draft.expires_at_ms is not None and draft.expires_at_ms <= as_of_ms:
            reasons.append("expired")
        if current is not None:
            if draft.basis_digest != current.content_digest or draft.basis_version != current.content_version:
                reasons.append("content_changed")
            if draft.permission_digest != current.permission_digest:
                reasons.append("permission_changed")
        base = {
            "draft_id": draft.draft_id, "scope_id": draft.scope_id, "item_id": draft.item_id,
            "status": draft.status, "basis_version": draft.basis_version, "basis_digest": draft.basis_digest,
            "permission_digest": draft.permission_digest, "created_at_ms": draft.created_at_ms,
            "expires_at_ms": draft.expires_at_ms, "current_version": None if current is None else current.content_version,
            "current_digest": None if current is None else current.content_digest,
            "current_permission_digest": None if current is None else current.permission_digest,
        }
        if reasons:
            stale_drafts.append({**base, "reasons": reasons})
        else:
            fresh_drafts.append(base)
            fresh_by_key[key].append(draft)

    active_disputes: dict[str, tuple[DisputeMark, tuple[tuple[str, Any], tuple[str, Any]]]] = {}
    dispute_ids: set[tuple[str, Any]] = set()
    for raw in disputes:
        mark = _coerce(DisputeMark, raw, "disputes")
        did = _id_key(mark.dispute_id)
        if did in dispute_ids:
            raise LongitudinalError("duplicate_dispute", "dispute_id 不得重复")
        dispute_ids.add(did)
        if mark.opened_at_ms > as_of_ms:
            continue
        # 事务时间：观察时刻尚未解决的标记仍算未解决，即使之后会解决。
        if mark.status == "resolved" and mark.resolved_at_ms is not None and mark.resolved_at_ms <= as_of_ms:
            continue
        active_disputes[str(did)] = (mark, (_scope_key(mark.scope_id), _id_key(mark.item_id)))

    current_disputes_by_key: dict[tuple[tuple[str, Any], tuple[str, Any]], list[DisputeMark]] = defaultdict(list)
    stale_disputes: list[dict[str, Any]] = []
    for did, (mark, key) in sorted(active_disputes.items(), key=lambda pair: canonical_json(pair[1][0].dispute_id)):
        current = available.get(key)
        if current is None:
            stale_disputes.append({
                "dispute_id": mark.dispute_id, "scope_id": mark.scope_id, "item_id": mark.item_id,
                "status": "open", "reason": "item_unavailable",
                "content_version": mark.content_version, "content_digest": mark.content_digest,
            })
        elif mark.content_digest != current.content_digest or mark.content_version != current.content_version:
            stale_disputes.append({
                "dispute_id": mark.dispute_id, "scope_id": mark.scope_id, "item_id": mark.item_id,
                "status": "open", "reason": "stale_basis",
                "content_version": mark.content_version, "content_digest": mark.content_digest,
                "current_version": current.content_version, "current_digest": current.content_digest,
            })
        else:
            current_disputes_by_key[key].append(mark)

    unprocessed: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    recheck: list[dict[str, Any]] = []
    queued: list[dict[str, Any]] = []
    unchanged = 0
    for key in sorted(available, key=lambda pair: (_sort_key(pair[0][1], pair[1][1]))):
        item = available[key]
        receipt = latest_receipts.get(key)
        open_marks = current_disputes_by_key.get(key, [])
        has_fresh = bool(fresh_by_key.get(key))
        entry: dict[str, Any] | None = None
        category: str | None = None
        reasons: list[str] = []
        if receipt is None:
            category = "unprocessed"
            reasons.append("never_reviewed")
            entry = {
                "scope_id": item.scope_id, "item_id": item.item_id,
                "content_version": item.content_version, "content_digest": item.content_digest,
                "permission_digest": item.permission_digest, "updated_at_ms": item.updated_at_ms,
                "previous_receipt_id": None, "previous_version": None, "previous_digest": None,
                "reasons": reasons,
            }
        else:
            content_diff = receipt.content_digest != item.content_digest or receipt.content_version != item.content_version
            permission_diff = receipt.permission_digest != item.permission_digest
            if content_diff:
                category = "changed"
                reasons.append("content_changed")
                if permission_diff:
                    reasons.append("permission_changed")
                entry = {
                    "scope_id": item.scope_id, "item_id": item.item_id,
                    "content_version": item.content_version, "content_digest": item.content_digest,
                    "permission_digest": item.permission_digest, "updated_at_ms": item.updated_at_ms,
                    "previous_receipt_id": receipt.receipt_id,
                    "previous_version": receipt.content_version, "previous_digest": receipt.content_digest,
                    "reasons": reasons,
                }
            elif permission_diff:
                category = "recheck"
                reasons.append("permission_changed")
                entry = {
                    "scope_id": item.scope_id, "item_id": item.item_id,
                    "content_version": item.content_version, "content_digest": item.content_digest,
                    "permission_digest": item.permission_digest, "updated_at_ms": item.updated_at_ms,
                    "previous_receipt_id": receipt.receipt_id,
                    "previous_version": receipt.content_version, "previous_digest": receipt.content_digest,
                    "reasons": reasons,
                }
        if open_marks:
            if entry is None:
                category = "recheck"
                reasons = ["open_disagreement"]
                entry = {
                    "scope_id": item.scope_id, "item_id": item.item_id,
                    "content_version": item.content_version, "content_digest": item.content_digest,
                    "permission_digest": item.permission_digest, "updated_at_ms": item.updated_at_ms,
                    "previous_receipt_id": receipt.receipt_id,
                    "previous_version": receipt.content_version, "previous_digest": receipt.content_digest,
                    "reasons": reasons,
                }
            elif "open_disagreement" not in entry["reasons"]:
                entry["reasons"].append("open_disagreement")
        if entry is None:
            unchanged += 1
            continue
        entry["dispute_ids"] = [mark.dispute_id for mark in open_marks]
        entry["covered_by_fresh_draft"] = has_fresh
        entry["fresh_draft_ids"] = [draft.draft_id for draft in fresh_by_key.get(key, [])]
        if category == "unprocessed":
            unprocessed.append(entry)
        elif category == "changed":
            changed.append(entry)
        else:
            recheck.append(entry)
        if not has_fresh:
            queued.append(entry)

    open_disputes = [
        {
            "dispute_id": mark.dispute_id, "scope_id": mark.scope_id, "item_id": mark.item_id,
            "content_version": mark.content_version, "content_digest": mark.content_digest,
            "opened_at_ms": mark.opened_at_ms,
        }
        for marks in current_disputes_by_key.values() for mark in marks
    ]
    open_disputes.sort(key=lambda row: canonical_json([row["scope_id"], row["item_id"], row["dispute_id"]]))
    stale_drafts.sort(key=lambda row: canonical_json(row["draft_id"]))
    fresh_drafts.sort(key=lambda row: canonical_json(row["draft_id"]))
    stale_disputes.sort(key=lambda row: canonical_json(row["dispute_id"]))
    counts = {
        "input_items": len(item_map), "active_items": len(available), "future_items_ignored": future_items,
        "future_receipts_ignored": future_receipts, "active_drafts": active_draft_count,
        "unprocessed": len(unprocessed), "changed": len(changed), "recheck": len(recheck),
        "unchanged": unchanged, "queued": len(queued), "covered_by_fresh_draft": sum(
            1 for entry in unprocessed + changed + recheck if entry["covered_by_fresh_draft"]
        ),
        "fresh_drafts": len(fresh_drafts), "stale_drafts": len(stale_drafts),
        "open_disputes": len(open_disputes), "stale_disputes": len(stale_disputes),
    }
    return {
        "schema": COVERAGE_SCHEMA, "as_of_ms": as_of_ms,
        "unprocessed": unprocessed, "changed": changed, "recheck": recheck, "queued": queued,
        "open_disputes": open_disputes, "stale_disputes": stale_disputes,
        "fresh_drafts": fresh_drafts, "stale_drafts": stale_drafts,
        "counts": counts,
        "summary": (
            f"截至观察时刻共 {len(available)} 项可用内容：未处理 {len(unprocessed)}、内容变化 {len(changed)}、"
            f"待重核 {len(recheck)}、已覆盖不变 {unchanged}；实际排队 {len(queued)}，"
            f"过期/失效工作稿 {len(stale_drafts)}，当前未决分歧 {len(open_disputes)}。"
        ),
    }


# ================================================================ B. 成员动态/事件：身份、时间、更正、反例


@dataclass(frozen=True)
class MemberRecord:
    record_id: str
    group_id: str | int
    member_id: str | int
    identity_digest: str
    kind: str
    summary: str
    occurred_at_ms: int
    recorded_at_ms: int
    valid_from_ms: int | None = None
    valid_to_ms: int | None = None
    source_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "record_id", _identifier(self.record_id, "record_id"))
        object.__setattr__(self, "group_id", _identifier(self.group_id, "group_id"))
        object.__setattr__(self, "member_id", _identifier(self.member_id, "member_id"))
        object.__setattr__(self, "identity_digest", _digest(self.identity_digest, "identity_digest"))
        if self.kind not in ("event", "dynamic"):
            raise LongitudinalError("invalid_member_kind", "成员记录 kind 必须为 event 或 dynamic")
        object.__setattr__(self, "summary", _finite_text(self.summary, "summary", 1, 500, multiline=True))
        occurred = _nonneg_int(self.occurred_at_ms, "occurred_at_ms")
        recorded = _nonneg_int(self.recorded_at_ms, "recorded_at_ms")
        if recorded < occurred:
            raise LongitudinalError("invalid_member_time", "recorded_at_ms 不能早于 occurred_at_ms")
        object.__setattr__(self, "occurred_at_ms", occurred)
        object.__setattr__(self, "recorded_at_ms", recorded)
        if self.valid_from_ms is not None:
            object.__setattr__(self, "valid_from_ms", _nonneg_int(self.valid_from_ms, "valid_from_ms"))
        if self.valid_to_ms is not None:
            object.__setattr__(self, "valid_to_ms", _nonneg_int(self.valid_to_ms, "valid_to_ms"))
        if self.kind == "event":
            if self.valid_from_ms is not None and self.valid_from_ms != occurred:
                raise LongitudinalError("invalid_member_time", "事件发生时刻即有效起点，不能另设 valid_from_ms")
            end = self.valid_to_ms if self.valid_to_ms is not None else occurred + 1
            if end <= occurred:
                raise LongitudinalError("invalid_member_time", "事件有效期终点必须晚于发生时刻")
        else:
            if self.valid_from_ms is None or self.valid_to_ms is None:
                raise LongitudinalError("invalid_member_time", "成员动态必须同时给出有限的 valid_from_ms 与 valid_to_ms")
            if self.valid_from_ms < occurred:
                raise LongitudinalError("invalid_member_time", "动态生效起点不能早于首次观察到的事件时刻")
            if self.valid_to_ms <= self.valid_from_ms:
                raise LongitudinalError("invalid_member_time", "成员动态有效期终点必须晚于起点")
        refs = _string_refs(self.source_refs, "source_refs", maximum=20)
        object.__setattr__(self, "source_refs", refs)

    def window(self) -> tuple[int, int]:
        if self.kind == "event":
            return self.occurred_at_ms, (self.valid_to_ms if self.valid_to_ms is not None else self.occurred_at_ms + 1)
        assert self.valid_from_ms is not None and self.valid_to_ms is not None
        return self.valid_from_ms, self.valid_to_ms

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id, "group_id": self.group_id, "member_id": self.member_id,
            "identity_digest": self.identity_digest, "kind": self.kind, "summary": self.summary,
            "occurred_at_ms": self.occurred_at_ms, "recorded_at_ms": self.recorded_at_ms,
            "valid_from_ms": self.valid_from_ms, "valid_to_ms": self.valid_to_ms,
            "source_refs": list(self.source_refs),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "MemberRecord":
        allowed = {"record_id", "group_id", "member_id", "identity_digest", "kind", "summary",
                   "occurred_at_ms", "recorded_at_ms", "valid_from_ms", "valid_to_ms", "source_refs"}
        required = {"record_id", "group_id", "member_id", "identity_digest", "kind", "summary",
                    "occurred_at_ms", "recorded_at_ms"}
        if not isinstance(value, Mapping) or not required <= set(value) or set(value) - allowed:
            raise LongitudinalError("invalid_member_record", "成员记录字段不符合契约")
        return cls(
            record_id=value["record_id"], group_id=value["group_id"], member_id=value["member_id"],
            identity_digest=value["identity_digest"], kind=value["kind"], summary=value["summary"],
            occurred_at_ms=value["occurred_at_ms"], recorded_at_ms=value["recorded_at_ms"],
            valid_from_ms=value.get("valid_from_ms"), valid_to_ms=value.get("valid_to_ms"),
            source_refs=value.get("source_refs", ()),
        )


@dataclass(frozen=True)
class MemberCorrection:
    correction_id: str
    corrects_id: str
    group_id: str | int
    member_id: str | int
    identity_digest: str
    mode: str
    recorded_at_ms: int
    applies_retroactively: bool = False
    effective_from_ms: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "correction_id", _identifier(self.correction_id, "correction_id"))
        object.__setattr__(self, "corrects_id", _identifier(self.corrects_id, "corrects_id"))
        object.__setattr__(self, "group_id", _identifier(self.group_id, "group_id"))
        object.__setattr__(self, "member_id", _identifier(self.member_id, "member_id"))
        object.__setattr__(self, "identity_digest", _digest(self.identity_digest, "identity_digest"))
        if self.mode not in ("retract", "amend"):
            raise LongitudinalError("invalid_correction", "更正 mode 必须为 retract 或 amend")
        object.__setattr__(self, "recorded_at_ms", _nonneg_int(self.recorded_at_ms, "recorded_at_ms"))
        _optional_bool(self.applies_retroactively, "applies_retroactively")
        if self.effective_from_ms is not None:
            object.__setattr__(self, "effective_from_ms", _nonneg_int(self.effective_from_ms, "effective_from_ms"))
        if self.mode == "retract":
            if self.effective_from_ms is not None:
                raise LongitudinalError("invalid_correction", "撤回不需要有效起点")
        else:
            if self.applies_retroactively:
                if self.effective_from_ms is not None:
                    raise LongitudinalError("invalid_correction", "追溯替换不需要 effective_from_ms")
            elif self.effective_from_ms is None:
                raise LongitudinalError("invalid_correction", "非追溯替换必须给出 effective_from_ms")

    def to_dict(self) -> dict[str, Any]:
        return {
            "correction_id": self.correction_id, "corrects_id": self.corrects_id,
            "group_id": self.group_id, "member_id": self.member_id,
            "identity_digest": self.identity_digest, "mode": self.mode,
            "recorded_at_ms": self.recorded_at_ms, "applies_retroactively": self.applies_retroactively,
            "effective_from_ms": self.effective_from_ms,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "MemberCorrection":
        allowed = {"correction_id", "corrects_id", "group_id", "member_id", "identity_digest",
                   "mode", "recorded_at_ms", "applies_retroactively", "effective_from_ms"}
        required = {"correction_id", "corrects_id", "group_id", "member_id", "identity_digest",
                    "mode", "recorded_at_ms"}
        if not isinstance(value, Mapping) or not required <= set(value) or set(value) - allowed:
            raise LongitudinalError("invalid_correction", "更正记录字段不符合契约")
        return cls(
            correction_id=value["correction_id"], corrects_id=value["corrects_id"],
            group_id=value["group_id"], member_id=value["member_id"],
            identity_digest=value["identity_digest"], mode=value["mode"],
            recorded_at_ms=value["recorded_at_ms"],
            applies_retroactively=value.get("applies_retroactively", False),
            effective_from_ms=value.get("effective_from_ms"),
        )


@dataclass(frozen=True)
class _MemberDataset:
    records: dict[str, MemberRecord]
    all_records: tuple[MemberRecord, ...]
    corrections: tuple[MemberCorrection, ...]
    corrections_by_target: dict[str, MemberCorrection]


def _member_dataset(records: Sequence[MemberRecord | Mapping[str, Any]], corrections: Sequence[MemberCorrection | Mapping[str, Any]]) -> _MemberDataset:
    by_id: dict[str, MemberRecord] = {}
    all_records: list[MemberRecord] = []
    for raw in records:
        record = _coerce(MemberRecord, raw, "records")
        if record.record_id in by_id:
            raise LongitudinalError("duplicate_member_record", "成员记录 record_id 不得重复")
        by_id[record.record_id] = record
        all_records.append(record)
    correction_ids: set[str] = set()
    by_target: dict[str, MemberCorrection] = {}
    parsed_corrections: list[MemberCorrection] = []
    for raw in corrections:
        correction = _coerce(MemberCorrection, raw, "corrections")
        if correction.correction_id in correction_ids or correction.correction_id in by_id:
            raise LongitudinalError("duplicate_correction", "correction_id 与已有记录或更正重复")
        correction_ids.add(correction.correction_id)
        target = by_id.get(correction.corrects_id)
        if target is None:
            raise LongitudinalError("correction_target_missing", "更正指向不存在的成员记录")
        if (
            _id_key(correction.group_id) != _id_key(target.group_id)
            or _id_key(correction.member_id) != _id_key(target.member_id)
            or correction.identity_digest != target.identity_digest
        ):
            raise LongitudinalError("identity_mismatch", "更正只能作用于同群、同成员且同身份摘要的记录")
        if correction.recorded_at_ms < target.recorded_at_ms:
            raise LongitudinalError("invalid_correction_time", "更正记录时间不能早于被更正记录")
        if correction.corrects_id in by_target:
            raise LongitudinalError("correction_conflict", "同一成员记录只能有一条明确更正，避免冲突重放")
        if correction.mode == "amend" and not correction.applies_retroactively:
            start, end = target.window()
            assert correction.effective_from_ms is not None
            if not start < correction.effective_from_ms < end:
                raise LongitudinalError(
                    "invalid_correction_window",
                    "非追溯替换的 effective_from_ms 必须位于被更正记录有效期内；覆盖全段请用追溯替换",
                )
        by_target[correction.corrects_id] = correction
        parsed_corrections.append(correction)
    return _MemberDataset(by_id, tuple(all_records), tuple(parsed_corrections), by_target)


def _record_reason(
    record: MemberRecord,
    dataset: _MemberDataset,
    *,
    group_id: str | int,
    member_id: str | int,
    identity_digest: str,
    valid_at_ms: int,
    known_as_of_ms: int,
) -> tuple[str | None, int | None, int | None, str | None]:
    """返回 (排除原因或 None, 生效起点, 生效终点, 已知更正编号)。不返回他人的记录正文。"""
    if _id_key(record.group_id) != _id_key(group_id) or _id_key(record.member_id) != _id_key(member_id):
        return "other_subject", None, None, None
    if record.identity_digest != identity_digest:
        return "identity_changed", None, None, None
    if record.recorded_at_ms > known_as_of_ms:
        return "not_yet_recorded", None, None, None
    start, end = record.window()
    effective_end = end
    applied_correction_id: str | None = None
    correction = dataset.corrections_by_target.get(record.record_id)
    if correction is not None and correction.recorded_at_ms <= known_as_of_ms:
        applied_correction_id = correction.correction_id
        if correction.mode == "retract":
            return "retracted", None, None, applied_correction_id
        if correction.applies_retroactively:
            if valid_at_ms >= end:
                return "outside_validity", start, end, applied_correction_id
            return "superseded", None, None, applied_correction_id
        assert correction.effective_from_ms is not None
        effective_end = min(effective_end, correction.effective_from_ms)
        if valid_at_ms >= correction.effective_from_ms:
            if valid_at_ms >= end:
                return "outside_validity", start, end, applied_correction_id
            return "superseded", None, effective_end, applied_correction_id
    if valid_at_ms < start or valid_at_ms >= effective_end:
        return "outside_validity", start, effective_end, applied_correction_id
    return None, start, effective_end, applied_correction_id


def query_member_timeline(
    records: Sequence[MemberRecord | Mapping[str, Any]],
    corrections: Sequence[MemberCorrection | Mapping[str, Any]] = (),
    *,
    group_id: str | int,
    member_id: str | int,
    identity_digest: str,
    valid_at_ms: int,
    known_as_of_ms: int,
) -> dict[str, Any]:
    """查询某成员在某群、某身份摘要下，于 valid_at 有效且于 known_as_of 已知的时效记录。

    有效区间为左闭右开；事件默认只在发生时刻有效，动态必须给出有限有效期。一次近况绝不会
    被提升为永久画像。事务时间让已知截止前尚未记录的更正不生效，之后才生效。
    """
    group_id = _identifier(group_id, "group_id")
    member_id = _identifier(member_id, "member_id")
    identity_digest = _digest(identity_digest, "identity_digest")
    _nonneg_int(valid_at_ms, "valid_at_ms")
    _nonneg_int(known_as_of_ms, "known_as_of_ms")
    dataset = _member_dataset(records, corrections)
    effective: list[dict[str, Any]] = []
    excluded: Counter[str] = Counter()
    for record in dataset.all_records:
        reason, start, end, correction_id = _record_reason(
            record, dataset, group_id=group_id, member_id=member_id,
            identity_digest=identity_digest, valid_at_ms=valid_at_ms, known_as_of_ms=known_as_of_ms,
        )
        if reason is not None:
            excluded[reason] += 1
            continue
        assert start is not None and end is not None
        effective.append({
            "record_id": record.record_id, "kind": record.kind, "summary": record.summary,
            "occurred_at_ms": record.occurred_at_ms, "recorded_at_ms": record.recorded_at_ms,
            "effective_from_ms": start, "effective_to_ms": end, "open_ended": False,
            "source_refs": list(record.source_refs),
            "correction_id": correction_id,
        })
    effective.sort(key=lambda row: (row["occurred_at_ms"], canonical_json(row["record_id"])))
    return {
        "schema": TIMELINE_SCHEMA,
        "subject": {"group_id": group_id, "member_id": member_id, "identity_digest": identity_digest},
        "as_of": {"valid_at_ms": valid_at_ms, "known_as_of_ms": known_as_of_ms},
        "effective": effective, "excluded_counts": dict(sorted(excluded.items())),
        "summary": {
            "effective_count": len(effective), "transient_only": True,
            "permanent_profile_allowed": False,
            "note": "仅返回同群、同成员且同身份摘要的时效记录；一次事件或近况不能外推为永久人物事实。",
        },
    }


_PERMANENT_CLAIM_KINDS = frozenset({"permanent", "trait", "profile", "durable", "stable"})


def trial_member_claim(
    records: Sequence[MemberRecord | Mapping[str, Any]],
    corrections: Sequence[MemberCorrection | Mapping[str, Any]] = (),
    *,
    group_id: str | int,
    member_id: str | int,
    identity_digest: str,
    valid_at_ms: int,
    known_as_of_ms: int,
    claim_label: str,
    requested_claim_kind: str,
    evidence_ids: Sequence[str],
    counterexample_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """对有时效的成员分类辅助做正例/反例与身份时间核验，永久化标签一律拒绝。"""
    group_id = _identifier(group_id, "group_id")
    member_id = _identifier(member_id, "member_id")
    identity_digest = _digest(identity_digest, "identity_digest")
    _nonneg_int(valid_at_ms, "valid_at_ms")
    _nonneg_int(known_as_of_ms, "known_as_of_ms")
    label = _finite_text(claim_label, "claim_label", 1, 240, multiline=True)
    if not isinstance(requested_claim_kind, str) or not requested_claim_kind:
        raise LongitudinalError("invalid_claim_kind", "requested_claim_kind 无效")
    if requested_claim_kind not in ("event", "time_bound_dynamic") and requested_claim_kind not in _PERMANENT_CLAIM_KINDS:
        raise LongitudinalError("invalid_claim_kind", "claim kind 必须为 event、time_bound_dynamic 或被拒绝的永久化类型")
    if (
        not isinstance(evidence_ids, (list, tuple)) or not 1 <= len(evidence_ids) <= 20
        or any(not isinstance(value, str) or not value for value in evidence_ids)
        or len(set(evidence_ids)) != len(evidence_ids)
    ):
        raise LongitudinalError("invalid_evidence", "evidence_ids 必须为 1 至 20 个不重复记录编号")
    if (
        not isinstance(counterexample_ids, (list, tuple)) or len(counterexample_ids) > 40
        or any(not isinstance(value, str) or not value for value in counterexample_ids)
        or len(set(counterexample_ids)) != len(counterexample_ids)
        or set(evidence_ids) & set(counterexample_ids)
    ):
        raise LongitudinalError("invalid_counterexamples", "counterexample_ids 必须至多 40 个不重复且不与正例重叠")
    dataset = _member_dataset(records, corrections)
    base: dict[str, Any] = {
        "schema": CLAIM_TRIAL_SCHEMA,
        "claim": {"label": label, "requested_kind": requested_claim_kind},
        "subject": {"group_id": group_id, "member_id": member_id, "identity_digest": identity_digest},
        "as_of": {"valid_at_ms": valid_at_ms, "known_as_of_ms": known_as_of_ms},
        "persistent_allowed": False, "time_bound": True,
        "identity_checked": True, "time_checked": True,
    }
    if requested_claim_kind in _PERMANENT_CLAIM_KINDS:
        return {
            **base, "allowed": False, "code": "permanent_fact_forbidden",
            "message": "成员动态或事件只能支持时间受限的表达，不能提案为永久特质或人物画像。",
            "supporting_ids": [], "rejected_evidence": [], "counterexample_results": [],
            "validity": None,
        }
    unknown_evidence = [record_id for record_id in evidence_ids if record_id not in dataset.records]
    unknown_counterexamples = [record_id for record_id in counterexample_ids if record_id not in dataset.records]
    if unknown_evidence or unknown_counterexamples:
        return {
            **base, "allowed": False, "code": "unknown_record",
            "message": "证据或反例引用了不存在的成员记录，不能确认边界。",
            "supporting_ids": [],
            "rejected_evidence": [{"id": record_id, "reason": "unknown_record"} for record_id in unknown_evidence],
            "counterexample_results": [{"id": record_id, "excluded": True, "reason": "unknown_record"} for record_id in unknown_counterexamples],
            "validity": None,
        }
    supporting_ids: list[str] = []
    rejected: list[dict[str, Any]] = []
    ranges: list[tuple[int, int]] = []
    for record_id in evidence_ids:
        record = dataset.records[record_id]
        reason, start, end, correction_id = _record_reason(
            record, dataset, group_id=group_id, member_id=member_id,
            identity_digest=identity_digest, valid_at_ms=valid_at_ms, known_as_of_ms=known_as_of_ms,
        )
        if reason is None and requested_claim_kind == "event" and record.kind != "event":
            reason = "kind_mismatch"
        if reason is None and requested_claim_kind == "time_bound_dynamic" and record.kind != "dynamic":
            reason = "kind_mismatch"
        if reason is not None:
            rejected.append({"id": record_id, "reason": reason, "correction_id": correction_id})
        else:
            assert start is not None and end is not None
            supporting_ids.append(record_id)
            ranges.append((start, end))
    counterexample_results: list[dict[str, Any]] = []
    matched_counterexamples: list[str] = []
    for record_id in counterexample_ids:
        record = dataset.records[record_id]
        reason, _, _, _ = _record_reason(
            record, dataset, group_id=group_id, member_id=member_id,
            identity_digest=identity_digest, valid_at_ms=valid_at_ms, known_as_of_ms=known_as_of_ms,
        )
        if reason is None and requested_claim_kind == "event" and record.kind != "event":
            reason = "kind_mismatch"
        if reason is None and requested_claim_kind == "time_bound_dynamic" and record.kind != "dynamic":
            reason = "kind_mismatch"
        excluded = reason is not None
        counterexample_results.append({"id": record_id, "excluded": excluded, "reason": reason})
        if not excluded:
            matched_counterexamples.append(record_id)
    if rejected or not supporting_ids:
        return {
            **base, "allowed": False, "code": "evidence_guard_rejected",
            "message": "至少一条正例不满足同群同身份、已知截止、有效期或记录类型约束。",
            "supporting_ids": supporting_ids, "rejected_evidence": rejected,
            "counterexample_results": counterexample_results, "validity": None,
        }
    if matched_counterexamples:
        return {
            **base, "allowed": False, "code": "counterexample_matched",
            "message": "至少一条反例在当前身份与时间边界下仍有效，不能据此作分类辅助。",
            "supporting_ids": supporting_ids, "rejected_evidence": rejected,
            "counterexample_results": counterexample_results, "validity": None,
        }
    valid_from = max(start for start, _ in ranges)
    valid_until = min(end for _, end in ranges)
    if valid_until <= valid_from:  # 正例都已在该时刻有效，正常交集非空；保守兜底
        return {
            **base, "allowed": False, "code": "evidence_guard_rejected",
            "message": "正例有效期交集为空。",
            "supporting_ids": supporting_ids, "rejected_evidence": rejected,
            "counterexample_results": counterexample_results, "validity": None,
        }
    validity = (
        {"mode": "occurrence", "valid_from_ms": valid_from, "valid_until_ms": valid_until}
        if requested_claim_kind == "event"
        else {"mode": "time_bound", "valid_from_ms": valid_from, "valid_until_ms": valid_until}
    )
    return {
        **base, "allowed": True, "code": "ok", "message": "正反例均通过同群同身份、已知截止与有限时效核验。",
        "supporting_ids": supporting_ids, "rejected_evidence": [],
        "counterexample_results": counterexample_results, "validity": validity,
    }


__all__ = [
    "COVERAGE_SCHEMA", "TIMELINE_SCHEMA", "CLAIM_TRIAL_SCHEMA", "LongitudinalError",
    "ContentItem", "ReviewReceipt", "WorkDraft", "DisputeMark", "MemberRecord", "MemberCorrection",
    "analyze_longitudinal_coverage", "query_member_timeline", "trial_member_claim",
]
