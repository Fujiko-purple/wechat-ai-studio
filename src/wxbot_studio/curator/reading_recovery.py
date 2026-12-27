"""Compact delivered read operations into an ancestry-bound private checkpoint.

This does not replace normal operation replay. It replaces only read operations
whose authority is already represented by a verified server coverage ledger.
Historical tool payloads stay in activity records, never in the new model input.
"""
from __future__ import annotations

from copy import deepcopy
import re

from ..ontology.draft_policy import digest
from .manifest import Problem

VERSION = 1
MATERIAL_TOOLS = frozenset({"read_material", "read_classifications", "read_field_templates", "read_records"})
SOURCE_TOOLS = frozenset({"read_sources"})
FOLDABLE = MATERIAL_TOOLS | SOURCE_TOOLS
_HEX = re.compile(r"[0-9a-f]{64}")
_ARGS = {
    "read_material": {"kind", "id", "field", "version", "offset", "limit"},
    "read_classifications": {"class_id", "include_retired", "offset", "limit"},
    "read_field_templates": {"template_id", "include_retired", "offset", "limit"},
    "read_records": {"record_id", "template_id", "offset", "limit"},
    "read_sources": {"object_id", "cursor", "limit", "chars"},
}
RESUME_NOTICE = ("之前的已读范围和版本已由服务器重新核对，累计进度保留。"
                 "历史正文没有放进这次模型上下文；不要声称记得全部原文。"
                 "需要具体引文、细节或比较依据时请重新读取相应字段或来源；从未读范围继续。")


def _fail():
    raise Problem("累计阅读断点的身份、版本或内容不可核实，请重新预览。", 409)


def _hint(tool, args):
    if (tool not in FOLDABLE or not isinstance(args, dict) or set(args) - _ARGS[tool]
            or any(not isinstance(key, str) for key in args)):
        _fail()
    for value in args.values():
        if value is None or type(value) is bool:
            continue
        if type(value) is int and 0 <= value < 2**63:
            continue
        if isinstance(value, str) and len(value) <= 256:
            continue
        _fail()
    return {"tool": tool, "arguments": deepcopy(args)}


def _checkpoint(value):
    if (not isinstance(value, dict) or set(value) != {"version", "owner", "reading_state", "source_state", "folded_counts", "last_reads"}
            or value.get("version") != VERSION or not isinstance(value.get("owner"), str)
            or not 1 <= len(value["owner"]) <= 80):
        _fail()
    counts, hints = value.get("folded_counts"), value.get("last_reads")
    if (not isinstance(counts, dict) or set(counts) - FOLDABLE
            or any(type(n) is not int or not 0 <= n < 2**63 for n in counts.values())
            or not isinstance(hints, list) or len(hints) > 8):
        _fail()
    for item in hints:
        if not isinstance(item, dict) or set(item) != {"tool", "arguments"}:
            _fail()
        _hint(item["tool"], item["arguments"])
    reading, source = value["reading_state"], value["source_state"]
    if reading is not None:
        if (not isinstance(reading, dict) or set(reading) != {
                "schema_version", "task_id", "account", "group", "binding", "entries", "state_digest"}
                or reading.get("task_id") != value["owner"] or not isinstance(reading.get("entries"), dict)
                or reading.get("state_digest") != digest({k: v for k, v in reading.items() if k != "state_digest"})):
            _fail()
    if source is not None and (not isinstance(source, dict) or set(source) != {"version", "snapshot", "reads", "processed"}):
        _fail()
    if any(counts.get(tool, 0) for tool in MATERIAL_TOOLS) and reading is None:
        _fail()
    if any(counts.get(tool, 0) for tool in SOURCE_TOOLS) and source is None:
        _fail()
    return value


def compact(operations, *, owner_task_id, reading_state=None, source_state=None, previous=None):
    """Called AFTER successful observation acknowledgement and before record().

    The returned operations retain the old order and validation semantics. Pass
    only that remainder to recovery.record's existing non-reading operation cap,
    then attach reading_checkpoint to the resulting point before its digest is
    signed/stored. ``previous`` must come from an already verified parent point.
    """
    if (not isinstance(operations, list) or any(not isinstance(op, dict) for op in operations)
            or not isinstance(owner_task_id, str) or not 1 <= len(owner_task_id) <= 80):
        _fail()
    old = _checkpoint(previous) if previous is not None else None
    counts = deepcopy(old["folded_counts"]) if old else {}
    hints = deepcopy(old["last_reads"]) if old else []
    kept = []
    for operation in operations:
        tool = operation.get("tool")
        backed = tool in MATERIAL_TOOLS and reading_state is not None or tool in SOURCE_TOOLS and source_state is not None
        # A receipt or write payload never disappears merely because its tool
        # name resembles a read. Future operation forms remain ordinary replay.
        if (not backed or set(operation) - {"tool", "arguments", "digest", "automatic"}
                or not isinstance(operation.get("digest"), str) or not _HEX.fullmatch(operation["digest"])):
            kept.append(deepcopy(operation))
            continue
        hint = _hint(tool, operation.get("arguments"))
        counts[tool] = counts.get(tool, 0) + 1
        hints.append(hint)
        hints = hints[-8:]
    # A confirmed short inspect is deliberately replayed (not folded), but its
    # reading authority must already exist while later program receipts replay.
    # Unsent inspections never exported a reading_state and cannot enter here.
    confirmed_materials = isinstance(reading_state, dict) and bool(reading_state.get("entries"))
    confirmed_sources = isinstance(source_state, dict) and bool(source_state.get("reads"))
    if not counts and not confirmed_materials and not confirmed_sources:
        return {"operations": kept, "reading_checkpoint": None}
    checkpoint = {"version": VERSION, "owner": str(owner_task_id),
                  "reading_state": deepcopy(reading_state), "source_state": deepcopy(source_state),
                  "folded_counts": counts, "last_reads": hints}
    _checkpoint(checkpoint)
    return {"operations": kept, "reading_checkpoint": checkpoint}


def restore(point, expected_digest, owners, workbench, source_reader):
    """Restore private coverage only after the runner verifies recovery ancestry.

    ``owners`` must be produced by receipt_owners from Journal, never the model
    or the request body. Exact snapshots, field lengths and permissions are
    checked live. The returned source_reader is a new verified reader; the
    supplied source_reader remains unchanged if restoration fails.
    """
    if (not isinstance(point, dict) or not isinstance(expected_digest, str)
            or digest(point) != expected_digest or not isinstance(owners, (tuple, list))
            or any(not isinstance(owner, str) for owner in owners)):
        _fail()
    checkpoint = _checkpoint(point.get("reading_checkpoint"))
    if checkpoint["owner"] not in owners:
        _fail()
    saved_reading, saved_sources = checkpoint["reading_state"], checkpoint["source_state"]
    if saved_reading is not None and workbench is None or saved_sources is not None and source_reader is None:
        _fail()
    before = None
    if workbench is not None:
        before = (deepcopy(workbench.reads), deepcopy(workbench.coverage.entries), deepcopy(workbench.pending_readings))
    try:
        progress = None
        if saved_reading is not None:
            progress = workbench.restore_reading_state(saved_reading, allowed_task_ids=owners)
            if (len(progress["objects"]) != len(saved_reading["entries"])
                    or any(item["status"] == "invalidated" for item in progress["objects"])):
                _fail()
        restored_sources = source_reader
        source_progress = None
        if saved_sources is not None:
            restored_sources = type(source_reader)(source_reader.world, source_reader.scope,
                                                  source_reader.grant, state=saved_sources)
            source_progress = restored_sources.status()
    except Exception:
        if before is not None:
            workbench.reads, workbench.coverage.entries, workbench.pending_readings = before
        raise
    return {"source_reader": restored_sources, "reading_progress": progress, "source_progress": source_progress,
            "folded_counts": deepcopy(checkpoint["folded_counts"]),
            "last_reads": deepcopy(checkpoint["last_reads"]), "instruction": RESUME_NOTICE}
